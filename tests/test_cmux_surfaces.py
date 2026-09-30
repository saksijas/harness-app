from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator import process_identity
from hermes_orchestrator.channel_names import CHANNEL_ENTRY, LEGACY_CHANNEL_ENTRY
from hermes_orchestrator.channel_trust import (
    APPROVED_PROMPT_PATTERN,
    ChannelTrustAnchors,
    ChannelTrustGate,
    TrustVerdict,
    argv_template_match,
    migrated_template,
)
from hermes_orchestrator.cmux import (
    ADOPTION_PROBE_NONCE_PATTERN,
    ADOPTION_PROBE_REPLY,
    CmuxAccessDenied,
    CmuxError,
    CmuxProtocolError,
    CmuxSurfaceRef,
    CmuxUnavailable,
    CmuxWorkspaceGroup,
    PaneInputToken,
    staged_draft_line,
)
from hermes_orchestrator.cmux_surfaces import (
    _CLASSIC_COMMAND,
    SKIP_PERMISSIONS_FLAG,
    ChannelTrustConfirmer,
    CmuxAdoptionBarrier,
    CmuxBindingConflict,
    CmuxDeadLeadSweep,
    CmuxHibernationGate,
    CmuxResidualSweep,
    CmuxSurfaceBindings,
    CmuxSurfaceReconciler,
    Deadline,
    HibernationDecision,
    ResidualSweepReport,
    classic_channel_command,
    live_claude_argv,
    managed_claude_worker_alive,
)
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.launch_packages import LaunchPackage
from hermes_orchestrator.provider_sessions import ProviderSessionReceipts
from hermes_orchestrator.system_winddown import request_wind_down

NOW = datetime(2026, 8, 28, 12, tzinfo=UTC)

ORCH = CmuxSurfaceRef(
    workspace_uuid="11111111-1111-4111-8111-111111111111",
    surface_uuid="11111111-1111-4111-8111-222222222222",
)
LEAD = CmuxSurfaceRef(
    workspace_uuid="33333333-3333-4333-8333-333333333333",
    surface_uuid="33333333-3333-4333-8333-444444444444",
)
FRESH = CmuxSurfaceRef(
    workspace_uuid="55555555-5555-4555-8555-555555555555",
    surface_uuid="55555555-5555-4555-8555-666666666666",
)
THIRD = CmuxSurfaceRef(
    workspace_uuid="77777777-7777-4777-8777-777777777777",
    surface_uuid="77777777-7777-4777-8777-888888888888",
)

#: The second visible cell of the same project -- the harness lane's
#: seat, which start-lane creates with no trust anchor of its own.
HARNESS = CmuxSurfaceRef(
    workspace_uuid="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    surface_uuid="aaaaaaaa-aaaa-4aaa-8aaa-bbbbbbbbbbbb",
)

SESSION = "99999999-9999-4999-8999-999999999999"
# The replacement session a managed rotation seats.
SESSION_2 = "88888888-8888-4888-8888-888888888888"
# The harness lane's own session.
HARNESS_SESSION = "77777777-7777-4777-8777-999999999999"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    counter = iter(range(1, 100))
    return CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
        ids=lambda: f"binding-{next(counter)}",
    )


@pytest.fixture
def provider_sessions(database: Database) -> ProviderSessionReceipts:
    return ProviderSessionReceipts(database, EventStore(database))


def bind_demo_lead(bindings: CmuxSurfaceBindings, ref: CmuxSurfaceRef = LEAD) -> object:
    return bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=ref,
    )


def bind_harness_lead(bindings: CmuxSurfaceBindings) -> object:
    return bindings.bind_lead(
        project_key="demo",
        cell_id="cell-harness",
        session_id=HARNESS_SESSION,
        profile_alias="max-a",
        ref=HARNESS,
    )


def event_types(database: Database) -> list[str]:
    rows = database.execute(
        "SELECT event_type FROM events "
        "WHERE aggregate_type = 'cmux_binding' ORDER BY sequence"
    ).fetchall()
    return [str(row["event_type"]) for row in rows]


def intent_event_types(database: Database) -> list[str]:
    rows = database.execute(
        "SELECT event_type FROM events "
        "WHERE aggregate_type = 'cmux_intent' ORDER BY sequence"
    ).fetchall()
    return [str(row["event_type"]) for row in rows]


class SimulatedCrash(BaseException):
    """Process death at an exact point: no except-Exception handler,
    compensation, or context manager in production code may observe it."""


@dataclass
class FakePort:
    live: set[CmuxSurfaceRef] = field(default_factory=set)
    created: list[dict[str, object]] = field(default_factory=list)
    resumes: list[tuple[CmuxSurfaceRef, str]] = field(default_factory=list)
    statuses: list[tuple[str, str, str]] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    renames: list[tuple[str, str]] = field(default_factory=list)
    groups: list[tuple[str, str]] = field(default_factory=list)
    #: INFRA-459: the live ``workspace-group list`` fixture --
    #: configured per test, and mutated by a successful
    #: ``add_workspace_to_group`` below exactly like cmux itself would
    #: (the workspace's own ref joins the matching group's members), so
    #: a second launch pass through the SAME fake sees the idempotent
    #: already-a-member state without the test re-wiring it by hand.
    workspace_group_list: list[CmuxWorkspaceGroup] = field(default_factory=list)
    titles: dict[str, str] = field(default_factory=dict)
    deny: bool = False
    next_refs: list[CmuxSurfaceRef] = field(default_factory=list)
    fail: dict[str, CmuxError] = field(default_factory=dict)
    crash: str | None = None
    on_create: Callable[[str], None] | None = None
    screen: str = ""
    screen_reads: int = 0
    confirmed: list[CmuxSurfaceRef] = field(default_factory=list)
    probed: list[CmuxSurfaceRef] = field(default_factory=list)
    probe_nonces: list[str] = field(default_factory=list)
    ownership_tokens: list[PaneInputToken] = field(default_factory=list)

    def _maybe_fail(self, operation: str) -> None:
        error = self.fail.get(operation)
        if error is not None:
            raise error

    async def ping(self) -> None:
        if self.deny:
            raise CmuxAccessDenied("cmux socket denied this process")

    async def create_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        command: str | None = None,
        env: dict[str, str] | None = None,
        resolve_marker: str | None = None,
    ) -> CmuxSurfaceRef:
        self._maybe_fail("create_workspace")
        if self.on_create is not None:
            self.on_create(title)
        if self.crash == "before_create":
            raise SimulatedCrash("process died before the external create")
        self.created.append(
            {
                "title": title,
                "cwd": cwd,
                "command": command,
                "env": env,
                "resolve_marker": resolve_marker,
            }
        )
        ref = self.next_refs.pop(0)
        self.live.add(ref)
        self.titles[ref.workspace_uuid] = title
        if self.crash == "after_create":
            # The workspace exists externally, but the caller never
            # observed the returned identities.
            raise SimulatedCrash(
                "process died before the returned identities were persisted"
            )
        return ref

    async def live_workspace_uuids(self) -> frozenset[str]:
        self._maybe_fail("live_workspace_uuids")
        return frozenset(ref.workspace_uuid for ref in self.live)

    async def surface_alive(self, ref: CmuxSurfaceRef) -> bool:
        self._maybe_fail("surface_alive")
        return ref in self.live

    async def close_workspace(self, workspace_uuid: str) -> None:
        self._maybe_fail("close_workspace")
        self.closed.append(workspace_uuid)
        self.live = {ref for ref in self.live if ref.workspace_uuid != workspace_uuid}

    async def set_surface_resume(self, ref: CmuxSurfaceRef, command: str) -> None:
        self._maybe_fail("set_surface_resume")
        self.resumes.append((ref, command))

    async def set_status(self, workspace_uuid: str, key: str, value: str) -> None:
        self.statuses.append((workspace_uuid, key, value))

    async def rename_workspace(self, workspace_uuid: str, title: str) -> None:
        self._maybe_fail("rename_workspace")
        self.renames.append((workspace_uuid, title))
        self.titles[workspace_uuid] = title

    async def workspace_groups(self) -> tuple[CmuxWorkspaceGroup, ...]:
        self._maybe_fail("workspace_groups")
        return tuple(self.workspace_group_list)

    async def add_workspace_to_group(self, workspace_uuid: str, group: str) -> None:
        self._maybe_fail("add_workspace_to_group")
        self.groups.append((workspace_uuid, group))
        # Mirror the real CLI: the workspace joins the group's own
        # member listing, by ref -- so a replayed call against this
        # same fake finds it already a member.
        self.workspace_group_list = [
            candidate
            if candidate.ref != group
            else CmuxWorkspaceGroup(
                name=candidate.name,
                ref=candidate.ref,
                anchor_workspace_ref=candidate.anchor_workspace_ref,
                member_workspace_refs=(
                    *candidate.member_workspace_refs,
                    workspace_uuid,
                ),
            )
            for candidate in self.workspace_group_list
        ]

    async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
        self._maybe_fail("read_screen")
        self.screen_reads += 1
        return self.screen

    async def confirm_channel_dialog(self, ref: CmuxSurfaceRef) -> None:
        self._maybe_fail("confirm_channel_dialog")
        self.confirmed.append(ref)

    async def send_adoption_probe(self, ref: CmuxSurfaceRef, nonce: str) -> None:
        self._maybe_fail("send_adoption_probe")
        self.probed.append(ref)
        self.probe_nonces.append(nonce)

    async def send_adoption_probe_if_empty(
        self,
        ref: CmuxSurfaceRef,
        nonce: str,
        *,
        ownership: PaneInputToken | None,
        lines: int = 40,
    ) -> str:
        # Mirrors ``CmuxCliAdapter.send_adoption_probe_if_empty``
        # exactly (Sol correction f53b8ff7 packet 2): fail closed with
        # no ownership token (nothing read, nothing sent), refuse a
        # token for another pane, then a fresh re-read through
        # ``self.read_screen`` (so a subclass overriding it, e.g.
        # ``SequencedScreenPort``, is consulted here too) and a
        # conditional send through ``self.send_adoption_probe`` --
        # never the raw cmux call directly, so an overriding
        # subclass's own bookkeeping still runs on the send path.
        if ownership is None:
            return "probe_unavailable"
        if ownership.ref != ref:
            raise ValueError(
                "the pane-input ownership token does not cover the target pane"
            )
        self.ownership_tokens.append(ownership)
        screen = await self.read_screen(ref, lines=lines)
        if staged_draft_line(screen) is not None:
            return "draft_present"
        await self.send_adoption_probe(ref, nonce)
        return "sent"

    async def find_workspace_uuids(self, *, title_marker: str) -> frozenset[str]:
        self._maybe_fail("find_workspace_uuids")
        # Mirrors the real adapter: the marker matches only as an exact
        # whitespace-delimited token, never as a bare substring.
        pattern = re.compile(rf"(?<!\S){re.escape(title_marker)}(?!\S)")
        live_uuids = {ref.workspace_uuid for ref in self.live}
        return frozenset(
            workspace_uuid
            for workspace_uuid, title in self.titles.items()
            if workspace_uuid in live_uuids and pattern.search(title)
        )


class FakeProfileDirs:
    def __init__(self, dirs: dict[str, Path]) -> None:
        self._dirs = dirs

    def config_dir(self, alias: str) -> Path:
        return self._dirs[alias]


class FakeChannelLaunch:
    """Records launch-material generation and retirement."""

    def __init__(
        self,
        config: Path | None = None,
        error: Exception | None = None,
    ) -> None:
        self.config = config
        self.error = error
        self.generated: list[dict[str, object]] = []
        self.cleaned: list[str] = []

    def generate(self, **kwargs: object) -> Path:
        self.generated.append(kwargs)
        if self.error is not None:
            raise self.error
        assert self.config is not None
        return self.config

    def cleanup(self, session_id: str) -> None:
        self.cleaned.append(session_id)


def reconciler(
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    *,
    environ: dict[str, str] | None = None,
    profiles: dict[str, Path] | None = None,
    prompt_files: dict[str, Path] | None = None,
    channel_launch: FakeChannelLaunch | None = None,
    control: ControlOperations | None = None,
    channel_trust: object | None = None,
    launch_packages: Callable[[str, int], object | None] | None = None,
    worker_generations: Callable[[str], int | None] | None = None,
    provider_sessions: object | None = None,
    software_revision: str | None = None,
    cohort: Callable[[str], tuple[str, str] | None] | None = None,
    session_acknowledger: object | None = None,
    cmux_cli: str | None = None,
    worker_strict_mcp_config: bool = False,
    root_probe: Callable[[str], object | None] | None = None,
    processes: Callable[[], object] | None = None,
    seat_credential_prefix: Callable[[str], tuple[str, ...] | None] | None = None,
) -> CmuxSurfaceReconciler:
    return CmuxSurfaceReconciler(
        bindings=bindings,
        port=port,
        project_paths={"demo": Path("/repos/demo")},
        # INFRA-577: hermetic by default -- no session is running and
        # the process table is empty, never the host's own.
        root_probe=root_probe if root_probe is not None else (lambda _s: None),
        processes=(  # type: ignore[arg-type]
            processes if processes is not None else (lambda: ())
        ),
        prompt_files=prompt_files,
        profile_dirs=FakeProfileDirs(
            profiles if profiles is not None else {"max-a": Path("/profiles/max-a")}
        ),
        environ=environ or {},
        cmux_cli=cmux_cli,
        # Sol correction a06cbce0: restart recovery relaunches through
        # the channel launcher, so the tests compose one by default.
        channel_launch=(
            channel_launch
            if channel_launch is not None
            else FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            )
        ),
        control=control,
        channel_trust=channel_trust,
        launch_packages=launch_packages,
        worker_generations=worker_generations,
        provider_sessions=provider_sessions,
        software_revision=software_revision,
        cohort=cohort,
        session_acknowledger=session_acknowledger,
        worker_strict_mcp_config=worker_strict_mcp_config,
        seat_credential_prefix=seat_credential_prefix,
    )


def test_duplicate_orchestrator_activation_reuses_the_binding(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    first = bindings.bind_orchestrator(ORCH)
    second = bindings.bind_orchestrator(ORCH)

    assert second.binding_id == first.binding_id
    assert second.generation == 1
    assert event_types(database) == ["cmux_binding.bound"]


def test_next_orchestrator_generation_is_one_for_an_empty_ledger(
    bindings: CmuxSurfaceBindings,
) -> None:
    assert bindings.next_orchestrator_generation() == 1


def test_next_orchestrator_generation_is_the_ledger_max_plus_one_for_a_stale_row(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-260 correction 4: a stale/retired historical row with no
    active successor still counts -- the next generation is the
    ledger's MAX(generation) + 1, never a reused/duplicate ``1``."""

    stamp = NOW.isoformat()
    database.execute(
        "INSERT INTO cmux_surface_bindings("
        "binding_id, role, workspace_uuid, surface_uuid, generation, "
        "state, created_at, updated_at) "
        "VALUES ('binding-stale-35', 'orchestrator', 'ws-35', 'surf-35', "
        "35, 'stale', ?, ?)",
        (stamp, stamp),
    )

    assert bindings.active_orchestrator() is None
    assert bindings.next_orchestrator_generation() == 36


def test_next_orchestrator_generation_matches_what_bind_orchestrator_assigns(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """The helper never diverges from what ``bind_orchestrator`` itself
    commits -- for an active row (a replacement's target) as well as a
    stale one."""

    stamp = NOW.isoformat()
    database.execute(
        "INSERT INTO cmux_surface_bindings("
        "binding_id, role, workspace_uuid, surface_uuid, generation, "
        "state, created_at, updated_at) "
        "VALUES ('binding-active-35', 'orchestrator', 'ws-35', 'surf-35', "
        "35, 'active', ?, ?)",
        (stamp, stamp),
    )

    assert bindings.next_orchestrator_generation() == 36

    successor = bindings.replace(
        "binding-active-35", FRESH, reason="orchestrator_workspace_rebuilt"
    )
    assert successor.generation == 36


def test_orchestrator_ownership_never_transfers_silently(
    bindings: CmuxSurfaceBindings,
) -> None:
    bindings.bind_orchestrator(ORCH)

    with pytest.raises(CmuxBindingConflict):
        bindings.bind_orchestrator(FRESH)


def test_bind_orchestrator_with_a_session_name_stores_it(
    bindings: CmuxSurfaceBindings,
) -> None:
    bound = bindings.bind_orchestrator(ORCH, session_id="orchestrator")

    assert bound.session_id == "orchestrator"
    assert bindings.active_orchestrator().session_id == "orchestrator"


def test_bind_orchestrator_without_a_session_name_stays_null(
    bindings: CmuxSurfaceBindings,
) -> None:
    bound = bindings.bind_orchestrator(ORCH)

    assert bound.session_id is None
    assert bindings.active_orchestrator().session_id is None


def test_bind_orchestrator_refuses_a_malformed_session_name(
    bindings: CmuxSurfaceBindings,
) -> None:
    with pytest.raises(CmuxBindingConflict):
        bindings.bind_orchestrator(ORCH, session_id="not a bounded token")

    assert bindings.active_orchestrator() is None


def test_replace_carries_the_orchestrator_session_name_forward(
    bindings: CmuxSurfaceBindings,
) -> None:
    first = bindings.bind_orchestrator(ORCH, session_id="orchestrator")

    successor = bindings.replace(
        first.binding_id,
        FRESH,
        reason="orchestrator_workspace_rebuilt",
        session_id="orchestrator",
    )

    assert successor.session_id == "orchestrator"
    assert bindings.active_orchestrator().session_id == "orchestrator"


def test_replace_without_a_session_name_keeps_the_current_one(
    bindings: CmuxSurfaceBindings,
) -> None:
    first = bindings.bind_orchestrator(ORCH, session_id="orchestrator")

    successor = bindings.replace(
        first.binding_id, FRESH, reason="orchestrator_reseated"
    )

    assert successor.session_id == "orchestrator"


def test_replace_refuses_a_malformed_session_name(
    bindings: CmuxSurfaceBindings,
) -> None:
    first = bindings.bind_orchestrator(ORCH, session_id="orchestrator")

    with pytest.raises(CmuxBindingConflict):
        bindings.replace(
            first.binding_id,
            FRESH,
            reason="orchestrator_workspace_rebuilt",
            session_id="not a bounded token",
        )

    assert bindings.get(first.binding_id).state == "active"
    assert bindings.active_orchestrator().session_id == "orchestrator"


def test_duplicate_lead_activation_reuses_the_binding(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    first = bind_demo_lead(bindings)
    second = bind_demo_lead(bindings)

    assert second.binding_id == first.binding_id
    assert event_types(database) == ["cmux_binding.bound"]
    with pytest.raises(CmuxBindingConflict):
        bind_demo_lead(bindings, FRESH)


def test_replace_increments_generation_and_journals_lifecycle(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    first = bind_demo_lead(bindings)

    successor = bindings.replace(first.binding_id, FRESH, reason="surface_missing")

    assert successor.generation == 2
    assert successor.cell_id == "cell-demo"
    assert successor.session_id == SESSION
    assert bindings.get(first.binding_id).state == "stale"
    assert bindings.active_lead("cell-demo").binding_id == (successor.binding_id)
    assert event_types(database) == [
        "cmux_binding.bound",
        "cmux_binding.replaced",
        "cmux_binding.bound",
    ]


def test_closure_records_an_explicit_terminal_lifecycle_event(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seat = bindings.bind_orchestrator(ORCH)

    closed = bindings.mark_closed(seat.binding_id, reason="operator_closed")

    assert closed.state == "closed"
    assert bindings.active_orchestrator() is None
    # Idempotent re-close changes nothing; reviving a terminal row is a
    # conflict, never a silent transfer.
    assert (
        bindings.mark_closed(seat.binding_id, reason="operator_closed").state
        == "closed"
    )
    with pytest.raises(CmuxBindingConflict):
        bindings.mark_lost(seat.binding_id, reason="late")
    payload_reason = database.scalar(
        "SELECT json_extract(payload_json, '$.reason') FROM events "
        "WHERE event_type = 'cmux_binding.closed'"
    )
    assert str(payload_reason) == "operator_closed"


@pytest.mark.asyncio
async def test_socket_denial_fails_closed_leaving_bindings_untouched(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_demo_lead(bindings)
    port = FakePort(deny=True)

    report = await reconciler(bindings, port).reconcile()

    assert report.available is False
    assert bindings.active_lead("cell-demo").state == "active"
    assert port.created == []
    assert event_types(database) == ["cmux_binding.bound"]


@pytest.mark.asyncio
async def test_live_surfaces_verify_without_any_mutation(
    bindings: CmuxSurfaceBindings,
) -> None:
    binding = bind_demo_lead(bindings)
    port = FakePort(live={LEAD})

    report = await reconciler(bindings, port).reconcile()

    assert report.verified == (binding.binding_id,)
    assert report.replaced == () and report.lost == ()
    assert port.created == []


@pytest.mark.asyncio
async def test_stale_lead_surface_is_replaced_with_exact_identity(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    first = bind_demo_lead(bindings)
    port = FakePort(
        next_refs=[FRESH],
        workspace_group_list=[
            CmuxWorkspaceGroup(
                name="demo",
                ref="workspace_group:demo",
                anchor_workspace_ref=None,
                member_workspace_refs=(),
            )
        ],
    )
    launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))
    # Sol correction c5600e31: restart recovery now fails closed on
    # channel trust — a trigger that confirms is composed here so this
    # test still exercises the surface-replacement mechanics; the
    # trust-gating contract itself is covered by
    # ``TestReconcilerChannelTrust``.
    trust = FakeTrustTrigger(verdict=TrustVerdict(confirmed=True))
    prompt = Path("/runtime/prompts/claude-lead.md")

    report = await reconciler(
        bindings,
        port,
        prompt_files={"development": prompt},
        channel_launch=launch,
        channel_trust=trust,
    ).reconcile()

    successor = bindings.active_lead("cell-demo")
    assert report.replaced == (successor.binding_id,)
    assert successor.generation == first.generation + 1
    assert successor.ref == FRESH
    # One replacement journals the write-ahead row, then the old and new
    # generations atomically; generation increments exactly once.
    assert bindings.get(first.binding_id).state == "stale"
    assert event_types(database) == [
        "cmux_binding.bound",
        "cmux_binding.residual",
        "cmux_binding.replaced",
        "cmux_binding.bound",
    ]
    # Sol correction a06cbce0: the replacement workspace is created from
    # durable identity alone — recorded project cwd, the profile's exact
    # CLAUDE_CONFIG_DIR, and the exact channel-enabled classic launch
    # command normal seating composes for this Claude session; never a
    # blank terminal. The requested title carries the write-ahead
    # intent's unique marker; the visible title is restored once the
    # identities are durably bound.
    channel_command = classic_channel_command(
        SESSION,
        resume=True,
        channel_config=Path(f"/state/channels/{SESSION}.mcp.json"),
        prompt_file=prompt,
    )
    [created] = port.created
    assert created["cwd"] == Path("/repos/demo")
    assert created["command"] == channel_command
    # INFRA-291 Slice B: `_activate_lead_seat` is the managed launch
    # boundary, so its env always carries CMUX_CLAUDE_HOOKS_DISABLED
    # (no CMUX_CLAUDE_HOOK_CMUX_BIN here since neither `cmux_cli` nor
    # CMUX_BUNDLED_CLI_PATH is configured for this reconciler).
    assert created["env"] == {
        "CLAUDE_CONFIG_DIR": "/profiles/max-a",
        "CMUX_CLAUDE_HOOKS_DISABLED": "1",
        "VITEST_BROWSER_TRACE": "off",
    }
    assert str(created["title"]).startswith("[demo] Builder")
    assert port.titles[FRESH.workspace_uuid] == "[demo] Builder"
    # INFRA-459: a restart-recovery replacement joins the project group
    # exactly like a fresh launch -- the same managed launch boundary,
    # the same best-effort placement, resolved to the group's own ref.
    assert port.groups == [(FRESH.workspace_uuid, "workspace_group:demo")]
    assert port.resumes == [(FRESH, channel_command)]
    # The config is generation-stamped for the successor binding, so the
    # hub's registration check accepts exactly the reseated lead.
    [generated] = launch.generated
    assert generated["session_id"] == SESSION
    assert generated["generation"] == successor.generation
    # Classic-seat evidence is recorded exactly as normal seating
    # records it; the lead-intake transport and hub both require it.
    assert bindings.is_classic(successor.binding_id, SESSION) is True


@pytest.mark.asyncio
async def test_failed_channel_generation_fails_the_replacement_closed(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Sol correction a06cbce0: a replacement that cannot carry the
    channel-enabled classic launch command never binds an active seat
    over a blank terminal — the seat is recorded lost with one durable,
    actionable channel.blocked receipt."""

    first = bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    launch = FakeChannelLaunch(error=FileNotFoundError("no build"))
    control = ControlOperations(database, events=EventStore(database))

    report = await reconciler(
        bindings, port, channel_launch=launch, control=control
    ).reconcile()

    assert report.completed is True
    assert report.replaced == ()
    assert report.lost == (first.binding_id,)
    assert bindings.get(first.binding_id).state == "lost"
    assert bindings.active_lead("cell-demo") is None
    # No workspace is created and no resume is set: nothing visible
    # exists for the unlaunched seat.
    assert port.created == []
    assert port.resumes == []
    [receipt] = control.pending_for_session(SESSION)
    assert receipt.kind == "channel.blocked"
    assert receipt.result["launcher_error"] == "no build"
    assert "blank terminal" in str(receipt.reason)


@pytest.mark.asyncio
async def test_reconciler_without_a_launcher_never_seats_a_blank_terminal(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    first = bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    control = ControlOperations(database, events=EventStore(database))
    bare = CmuxSurfaceReconciler(
        bindings=bindings,
        port=port,
        project_paths={"demo": Path("/repos/demo")},
        profile_dirs=FakeProfileDirs({"max-a": Path("/profiles/max-a")}),
        environ={},
        control=control,
    )

    report = await bare.reconcile()

    assert report.replaced == ()
    assert report.lost == (first.binding_id,)
    assert bindings.get(first.binding_id).state == "lost"
    assert port.created == []
    [receipt] = control.pending_for_session(SESSION)
    assert receipt.kind == "channel.blocked"


@pytest.mark.asyncio
async def test_missing_profile_marks_the_seat_lost_instead_of_adopting(
    bindings: CmuxSurfaceBindings,
) -> None:
    binding = bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])

    report = await reconciler(
        bindings, port, profiles={"max-b": Path("/profiles/max-b")}
    ).reconcile()

    assert report.lost == (binding.binding_id,)
    assert bindings.get(binding.binding_id).state == "lost"
    assert port.created == []
    assert port.resumes == []


#: INFRA-495: the review seat's merger package, bound at its reviewer
#: CHANNEL generation (7), and a stale one at its WORKER generation (1)
#: -- the shared ``(seat_id, generation)`` key space the reconciler must
#: never resolve a Reviewer through.
_REVIEW_CHANNEL_GENERATION = 7
_REVIEW_WORKER_GENERATION = 1


def _review_package(content_hash: str) -> LaunchPackage:
    return LaunchPackage(
        content_hash=content_hash,
        role="merger",
        runtime="claude-code",
        model="opus",
        capabilities=(),
        instructions_path=Path(
            f"/state/packages/{content_hash}/instructions.md"
        ),
        required_skills=(),
        optional_skills=(),
        goal="",
    )


def _review_lane_reconciler(
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    *,
    repo: Path,
    review_checkout: Path,
    launch: FakeChannelLaunch,
    channel_lookup: bool = True,
) -> CmuxSurfaceReconciler:
    packages = {
        _REVIEW_CHANNEL_GENERATION: _review_package("c" * 64),
        _REVIEW_WORKER_GENERATION: _review_package("0" * 64),
    }
    return CmuxSurfaceReconciler(
        bindings=bindings,
        port=port,
        project_paths={"demo": repo},
        lane_project_paths={("demo", "review"): review_checkout},
        profile_dirs=FakeProfileDirs({"max-a": Path("/profiles/max-a")}),
        environ={},
        channel_launch=launch,
        launch_packages=lambda _cell, generation: packages.get(generation),
        worker_generations=lambda _cell: _REVIEW_WORKER_GENERATION,
        review_package_generations=(
            (
                lambda _cell, session: _REVIEW_CHANNEL_GENERATION
                if session == SESSION
                else None
            )
            if channel_lookup
            else None
        ),
    )


def _bind_review_lead(bindings: CmuxSurfaceBindings) -> object:
    return bindings.bind_lead(
        project_key="demo",
        cell_id="reviewer-seat:demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=LEAD,
        lane_role="review",
    )


@pytest.mark.asyncio
async def test_a_review_seat_whose_checkout_is_missing_is_lost_not_resumed(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """INFRA-490 correction e93e66e1. The migration case slice B's own
    operator step creates: a Reviewer launched in ``repo_path``, then
    ``worktree_root`` is configured, so the review lane now resolves to
    ``<worktree_root>/<project>/<repo>-review`` -- which only
    ``ReviewSeatRecovery._relaunch`` provisions. When cmux then loses the
    surface, the reconciler used to ``claude --resume`` the session in
    that missing directory. It is now recorded lost with
    ``checkout_missing`` and nothing is launched."""

    repo = tmp_path / "repo"
    repo.mkdir()
    review_checkout = tmp_path / "Work/worktrees/demo/repo-review"
    binding = _bind_review_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))

    report = await _review_lane_reconciler(
        bindings, port, repo=repo, review_checkout=review_checkout, launch=launch
    ).reconcile()

    assert report.replaced == ()
    assert report.lost == (binding.binding_id,)
    assert bindings.get(binding.binding_id).state == "lost"
    assert bindings.active_lead("reviewer-seat:demo") is None
    [payload] = [
        json.loads(row["payload_json"])
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'cmux_binding.lost' AND aggregate_id = ?",
            (binding.binding_id,),
        ).fetchall()
    ]
    assert payload["reason"] == "checkout_missing"
    # No resume was attempted: no workspace, no launch material.
    assert port.created == []
    assert port.resumes == []
    assert launch.generated == []
    assert not review_checkout.exists()


@pytest.mark.asyncio
async def test_a_review_seat_whose_checkout_exists_is_still_resumed_there(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """The control for the test above: the same binding with its
    checkout present is resumed in it exactly as before, so the missing
    directory is the only cause of ``checkout_missing``."""

    repo = tmp_path / "repo"
    repo.mkdir()
    review_checkout = tmp_path / "Work/worktrees/demo/repo-review"
    review_checkout.mkdir(parents=True)
    binding = _bind_review_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))

    report = await _review_lane_reconciler(
        bindings, port, repo=repo, review_checkout=review_checkout, launch=launch
    ).reconcile()

    # The resume is attempted in the checkout (this double confirms no
    # channel trust, so the successor itself is then recorded lost for
    # THAT reason -- not ``checkout_missing``).
    assert binding.binding_id not in report.lost
    assert port.resumes
    [created] = port.created
    assert created["cwd"] == review_checkout
    # INFRA-495: resumed on the CHANNEL generation's merger package,
    # never the stale package its worker generation keys.
    assert f"/state/packages/{'c' * 64}/instructions.md" in str(created["command"])
    assert "0" * 64 not in str(created["command"])


@pytest.mark.asyncio
async def test_a_review_seat_without_a_channel_package_lookup_fails_closed(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """INFRA-495: with no channel-keyed lookup composed, a review-lane
    seat is recorded lost -- never resumed on the worker generation's
    (stale) package, and never on the legacy prompt file. The review
    lane then relaunches it fresh."""

    repo = tmp_path / "repo"
    repo.mkdir()
    review_checkout = tmp_path / "Work/worktrees/demo/repo-review"
    review_checkout.mkdir(parents=True)
    binding = _bind_review_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))

    report = await _review_lane_reconciler(
        bindings,
        port,
        repo=repo,
        review_checkout=review_checkout,
        launch=launch,
        channel_lookup=False,
    ).reconcile()

    assert binding.binding_id in report.lost
    assert port.created == []


@pytest.mark.asyncio
async def test_orchestrator_reseats_only_into_its_own_cmux_seat(
    bindings: CmuxSurfaceBindings,
) -> None:
    binding = bindings.bind_orchestrator(ORCH)
    port = FakePort()
    seated = reconciler(
        bindings,
        port,
        environ={
            "CMUX_WORKSPACE_ID": FRESH.workspace_uuid,
            "CMUX_SURFACE_ID": FRESH.surface_uuid,
        },
    )

    report = await seated.reconcile()

    successor = bindings.active_orchestrator()
    assert report.replaced == (successor.binding_id,)
    assert successor.ref == FRESH
    assert successor.generation == binding.generation + 1
    assert port.created == []


@pytest.mark.asyncio
async def test_lost_orchestrator_seat_is_never_recreated_silently(
    bindings: CmuxSurfaceBindings,
) -> None:
    binding = bindings.bind_orchestrator(ORCH)
    port = FakePort()

    report = await reconciler(bindings, port).reconcile()

    assert report.lost == (binding.binding_id,)
    assert bindings.active_orchestrator() is None
    assert port.created == []


@pytest.mark.asyncio
async def test_seated_process_binds_the_missing_orchestrator_seat(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakePort()
    seated = reconciler(
        bindings,
        port,
        environ={
            "CMUX_WORKSPACE_ID": ORCH.workspace_uuid,
            "CMUX_SURFACE_ID": ORCH.surface_uuid,
        },
    )

    await seated.reconcile()

    assert bindings.active_orchestrator().ref == ORCH


class FakeSafety:
    def __init__(self, safe: set[tuple[str, str]]) -> None:
        self._safe = safe

    def current(self, cell_id: str, session_id: str) -> object | None:
        if (cell_id, session_id) in self._safe:
            return object()
        return None


def seed_cell(database: Database, state: str = "active") -> None:
    database.execute(
        "INSERT INTO project_cells("
        "cell_id, project_key, state, profile_alias, session_id, "
        "created_at, updated_at) VALUES "
        "('cell-demo', 'demo', ?, 'max-a', ?, ?, ?)",
        (state, SESSION, NOW.isoformat(), NOW.isoformat()),
    )


def seed_harness_cell(database: Database, state: str = "active") -> None:
    """A second cell of the SAME project -- the shape start-lane creates
    for the harness lane, which has no trust anchor of its own."""

    database.execute(
        "INSERT INTO project_cells("
        "cell_id, project_key, lane_role, state, profile_alias, "
        "session_id, created_at, updated_at) VALUES "
        "('cell-harness', 'demo', 'harness', ?, 'max-a', ?, ?, ?)",
        (state, HARNESS_SESSION, NOW.isoformat(), NOW.isoformat()),
    )


#: A brand-new project's first cell (INFRA-187 reopened, observed live
#: 2026-09-02) -- a DIFFERENT project than ``cell-demo``, with no
#: sibling of its own to adopt from.
NEW_PROJECT_SESSION = "66666666-6666-4666-8666-777777777777"
NEWPROJ = CmuxSurfaceRef(
    workspace_uuid="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    surface_uuid="cccccccc-cccc-4ccc-8ccc-dddddddddddd",
)


def seed_new_project_cell(database: Database, state: str = "active") -> None:
    """A cell in a project OTHER than ``demo`` -- the shape a brand-new
    project's first cell takes: no sibling anywhere in its own
    project."""

    database.execute(
        "INSERT INTO project_cells("
        "cell_id, project_key, lane_role, state, profile_alias, "
        "session_id, created_at, updated_at) VALUES "
        "('cell-newproj', 'harness-lab', 'development', ?, 'max-a', ?, ?, ?)",
        (state, NEW_PROJECT_SESSION, NOW.isoformat(), NOW.isoformat()),
    )


def bind_new_project_lead(bindings: CmuxSurfaceBindings) -> object:
    return bindings.bind_lead(
        project_key="harness-lab",
        cell_id="cell-newproj",
        session_id=NEW_PROJECT_SESSION,
        profile_alias="max-a",
        ref=NEWPROJ,
    )


def seed_running_lease(database: Database) -> None:
    database.execute(
        "INSERT INTO process_leases("
        "lease_id, worker_id, project_key, kind, pid, pgid, executable, "
        "cwd, create_time, state, acquired_at, updated_at) VALUES "
        "('lease-1', ?, 'demo', 'claude_lead', 4242, 4242, 'claude', "
        "'/repos/demo', 1.0, 'active', ?, ?)",
        (SESSION, NOW.isoformat(), NOW.isoformat()),
    )


def gate(
    database: Database,
    bindings: CmuxSurfaceBindings,
    *,
    safe: bool,
) -> CmuxHibernationGate:
    evidence = {("cell-demo", SESSION)} if safe else set()
    return CmuxHibernationGate(
        database=database,
        bindings=bindings,
        safety=FakeSafety(evidence),
    )


def test_hibernation_clears_only_an_idle_safe_restorable_lead(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database)
    bind_demo_lead(bindings)

    assert gate(database, bindings, safe=True).decide() == (
        HibernationDecision(clear=True)
    )


def test_running_lead_blocks_hibernation(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database)
    seed_running_lease(database)
    bind_demo_lead(bindings)

    decision = gate(database, bindings, safe=True).decide()

    assert decision.clear is False
    assert decision.blockers == ("cell-demo:running",)


def test_uncheckpointed_lead_blocks_hibernation(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database)
    bind_demo_lead(bindings)

    decision = gate(database, bindings, safe=False).decide()

    assert decision.blockers == ("cell-demo:uncheckpointed",)


def test_unrestorable_cell_state_blocks_hibernation(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database, state="handoff_required")
    bind_demo_lead(bindings)

    decision = gate(database, bindings, safe=True).decide()

    assert decision.blockers == ("cell-demo:unrestorable",)


def seater(
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    *,
    profiles: dict[str, Path] | None = None,
    prompt_files: dict[str, Path] | None = None,
    channel_launch: object | None = None,
    control: object | None = None,
    channel_trust: object | None = None,
    auth_probe: Callable[[str], bool] | None = None,
    launch_packages: Callable[[str, int], object | None] | None = None,
    worker_generations: Callable[[str], int | None] | None = None,
    provider_sessions: object | None = None,
    software_revision: str | None = None,
    cohort: Callable[[str], tuple[str, str] | None] | None = None,
    session_acknowledger: object | None = None,
    cmux_cli: str | None = None,
    environ: dict[str, str] | None = None,
    replacement_packages: Callable[[str, str], object | None] | None = None,
    replacement_package_materializer: (
        Callable[[str, str, str], object] | None
    ) = None,
    project_paths: dict[str, Path] | None = None,
    lane_project_paths: dict[tuple[str, str], Path] | None = None,
    project_short_ids: dict[str, str] | None = None,
    auto_compact_window: int | None = None,
    codex_seats: object | None = None,
) -> object:
    from hermes_orchestrator.cmux_surfaces import CmuxLeadSeater

    return CmuxLeadSeater(
        bindings=bindings,
        port=port,
        project_paths=project_paths or {"demo": Path("/repos/demo")},
        lane_project_paths=lane_project_paths,
        project_short_ids=project_short_ids,
        profile_dirs=FakeProfileDirs(
            profiles if profiles is not None else {"max-a": Path("/profiles/max-a")}
        ),
        prompt_files=prompt_files,
        channel_launch=channel_launch,
        control=control,
        channel_trust=channel_trust,
        auth_probe=auth_probe,
        launch_packages=launch_packages,
        worker_generations=worker_generations,
        provider_sessions=provider_sessions,
        software_revision=software_revision,
        cohort=cohort,
        session_acknowledger=session_acknowledger,
        cmux_cli=cmux_cli,
        replacement_packages=replacement_packages,
        replacement_package_materializer=replacement_package_materializer,
        environ=environ,
        # INFRA-436: absent by default, so every existing caller composes
        # the exact launch environment it always did.
        auto_compact_window=auto_compact_window,
        codex_seats=codex_seats,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_a_review_lane_seat_launches_in_its_own_checkout(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-396 critique I-1. ``lane_project_paths`` has been stored on
    this class since INFRA-219 R5b and read NOWHERE, so every lane
    resolved its cwd through ``project_paths[project_key]`` -- the
    development lead's own ``lead_cwd``. A managed Reviewer seated that
    way would open ``claude --dangerously-skip-permissions`` inside the
    Builder's live worktree and could corrupt in-flight work by
    checking out a candidate sha or running a suite there.

    A lane with an override launches in it; the development lane, which
    never has one, is byte-identically unaffected."""

    port = FakePort(next_refs=[LEAD, FRESH])
    builder_cwd = Path("/repos/demo-worktree")
    review_cwd = Path("/repos/demo")
    ensure = seater(
        bindings,
        port,
        project_paths={"demo": builder_cwd},
        lane_project_paths={("demo", "review"): review_cwd},
    )

    await ensure.ensure(
        project_key="demo",
        cell_id="reviewer-seat:demo",
        session_id=SESSION,
        profile_alias="max-a",
        lane_role="review",
    )
    await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )

    assert port.created[0]["cwd"] == review_cwd
    assert port.created[0]["cwd"] != builder_cwd
    # The development lane still resolves exactly as it always did.
    assert port.created[1]["cwd"] == builder_cwd


@pytest.mark.asyncio
async def test_a_review_lane_launch_exports_the_lane_and_other_lanes_do_not(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """INFRA-398. Nothing lane-specific is written to a profile's
    settings.json any more -- the SAME managed settings.json serves
    every lane, and the launch ENVIRONMENT says which role this seat
    plays. This is the same rule ``CMUX_CLAUDE_HOOKS_DISABLED`` already
    establishes for managed vs unmanaged launches of one profile.

    Asserted where it matters: the env the surface was actually created
    with, and the stored resume command a later respawn resends."""

    from hermes_orchestrator.codex_ponytail_guard import (
        LANE_ROLE_ENV,
        REVIEW_LANE_ROLE,
    )

    profile = tmp_path / "max-a"
    port = FakePort(next_refs=[LEAD, FRESH])
    ensure = seater(
        bindings,
        port,
        profiles={"max-a": profile},
        lane_project_paths={("demo", "review"): Path("/repos/demo")},
    )

    await ensure.ensure(
        project_key="demo",
        cell_id="reviewer-seat:demo",
        session_id=SESSION,
        profile_alias="max-a",
        lane_role="review",
    )
    review_env = port.created[0]["env"]
    assert review_env[LANE_ROLE_ENV] == REVIEW_LANE_ROLE

    await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )

    development_env = port.created[1]["env"]
    assert LANE_ROLE_ENV not in development_env
    # And the profile itself was never rewritten for either lane: no
    # settings write remains on any launch path.
    assert not (profile / "settings.json").exists()


@pytest.mark.asyncio
async def test_a_fresh_seat_carries_the_operator_naming_scheme_title(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-505: ``[<short id>] <role word>`` -- a development lead's
    workspace is titled ``[AO] Builder`` and a review lane's ``[AO]
    Reviewer``, for a project configured with ``short_id: AO``. Drives
    the real ``CmuxLeadSeater.ensure``/``_activate_lead_seat`` launch
    path over a schema-shaped ``FakePort`` (distinct workspace/surface
    uuids per seat, the same ``workspace_titles``/``create_workspace``
    shape the real cmux adapter carries) -- never a mock of the title
    function itself.
    """

    port = FakePort(
        next_refs=[LEAD, FRESH],
        workspace_group_list=[
            CmuxWorkspaceGroup(
                name="agent-orchestration",
                ref="workspace_group:ao",
                anchor_workspace_ref=None,
                member_workspace_refs=(),
            )
        ],
    )
    ensure = seater(
        bindings,
        port,
        project_paths={"agent-orchestration": Path("/repos/ao")},
        lane_project_paths={("agent-orchestration", "review"): Path("/repos/ao")},
        project_short_ids={"agent-orchestration": "AO"},
    )

    builder = await ensure.ensure(
        project_key="agent-orchestration",
        cell_id="cell-ao",
        session_id=SESSION,
        profile_alias="max-a",
    )
    reviewer = await ensure.ensure(
        project_key="agent-orchestration",
        cell_id="reviewer-seat:ao",
        session_id=SESSION_2,
        profile_alias="max-a",
        lane_role="review",
    )

    # Two distinct live workspaces, each carrying its own role's title.
    assert builder.ref.workspace_uuid != reviewer.ref.workspace_uuid
    assert port.titles[LEAD.workspace_uuid] == "[AO] Builder"
    assert port.titles[FRESH.workspace_uuid] == "[AO] Reviewer"
    # INFRA-459: both seats sit inside the SAME project folder -- the
    # operator's own ``agent-orchestration`` group, resolved by exact
    # name to its ref (distinct from the bracketed ``short_id`` above),
    # never a per-role group of their own.
    assert port.groups == [
        (LEAD.workspace_uuid, "workspace_group:ao"),
        (FRESH.workspace_uuid, "workspace_group:ao"),
    ]
    # No marker on either: the group existed and the add succeeded.
    assert [s for s in port.statuses if s[1] == "cmux_group"] == []


@pytest.mark.asyncio
async def test_a_fresh_seat_falls_back_to_the_project_key_with_no_short_id(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A project that never configures ``short_id`` (every project
    registered before INFRA-505) still gets the bracketed-title scheme
    -- just bracketing its own project key instead."""

    port = FakePort(next_refs=[LEAD])
    ensure = seater(bindings, port, project_paths={"demo": Path("/repos/demo")})

    await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
    )

    assert port.titles[LEAD.workspace_uuid] == "[demo] Builder"


@pytest.mark.asyncio
async def test_a_refused_group_add_never_blocks_the_launch(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-459: group placement is best-effort exactly like the title
    rename it sits beside -- a cmux failure adding the workspace to its
    project's (existing) group never fails, retries, or leaves unbound
    an activation that has already durably committed its identity. The
    failure is still recorded, visibly, as a ``cmux_group`` status
    marker on the workspace itself -- best-effort in its own right."""

    port = FakePort(
        next_refs=[LEAD],
        workspace_group_list=[
            CmuxWorkspaceGroup(
                name="demo",
                ref="workspace_group:demo",
                anchor_workspace_ref=None,
                member_workspace_refs=(),
            )
        ],
        fail={"add_workspace_to_group": CmuxUnavailable("timeout")},
    )
    ensure = seater(bindings, port)

    bound = await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
    )

    assert bound is not None
    assert bound.ref == LEAD
    assert bindings.active_lead("cell-demo").binding_id == bound.binding_id
    # The title -- a separate best-effort write -- still landed.
    assert port.titles[LEAD.workspace_uuid] == "[demo] Builder"
    assert port.groups == []
    assert port.statuses == [
        (LEAD.workspace_uuid, "cmux_group", "add_failed"),
    ]


@pytest.mark.asyncio
async def test_no_matching_group_never_blocks_the_launch(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-459: this candidate never creates or deletes a cmux group.
    A project whose folder does not exist yet (or whose configured name
    does not exactly match any live group -- never a prefix/substring
    match) still launches its seat; only a visible, non-fatal marker
    records that its group placement was skipped."""

    port = FakePort(
        next_refs=[LEAD],
        workspace_group_list=[
            CmuxWorkspaceGroup(
                name="pr2-reboot",
                ref="workspace_group:pr2",
                anchor_workspace_ref=None,
                member_workspace_refs=(),
            )
        ],
    )
    ensure = seater(bindings, port)

    bound = await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
    )

    assert bound is not None
    assert bindings.active_lead("cell-demo").binding_id == bound.binding_id
    assert port.titles[LEAD.workspace_uuid] == "[demo] Builder"
    # No group named exactly "demo" -- never added anywhere, never
    # created.
    assert port.groups == []
    assert port.workspace_group_list == [
        CmuxWorkspaceGroup(
            name="pr2-reboot",
            ref="workspace_group:pr2",
            anchor_workspace_ref=None,
            member_workspace_refs=(),
        )
    ]
    assert port.statuses == [
        (LEAD.workspace_uuid, "cmux_group", "not_found:demo"),
    ]


@pytest.mark.asyncio
async def test_a_failed_group_listing_never_blocks_the_launch(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-459: the ``workspace-group list`` read itself can fail
    (denial, timeout, a malformed response the adapter already turned
    into ``CmuxProtocolError``); the launch is unaffected either way,
    with the same visible, non-fatal marker."""

    port = FakePort(
        next_refs=[LEAD],
        fail={"workspace_groups": CmuxUnavailable("timeout")},
    )
    ensure = seater(bindings, port)

    bound = await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
    )

    assert bound is not None
    assert bindings.active_lead("cell-demo").binding_id == bound.binding_id
    assert port.groups == []
    assert port.statuses == [
        (LEAD.workspace_uuid, "cmux_group", "list_failed"),
    ]


@pytest.mark.asyncio
async def test_a_workspace_already_in_its_group_is_never_added_again(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-459: idempotent replay. A workspace cmux already lists as
    a member of its project's group (a prior pass that crashed after
    the real ``add`` but before this call returned, or cmux placed it
    there on create) is never re-added -- and, since nothing is wrong,
    no marker is set either."""

    port = FakePort(
        next_refs=[LEAD],
        workspace_group_list=[
            CmuxWorkspaceGroup(
                name="demo",
                ref="workspace_group:demo",
                anchor_workspace_ref=None,
                # The workspace this launch is ABOUT to create already
                # carries this exact identity as a group member --
                # schema-shaped, distinct from any other id this test
                # touches.
                member_workspace_refs=(LEAD.workspace_uuid,),
            )
        ],
    )
    ensure = seater(bindings, port)

    bound = await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
    )

    assert bound is not None
    assert bindings.active_lead("cell-demo").binding_id == bound.binding_id
    assert port.groups == []
    assert port.statuses == []


@pytest.mark.asyncio
async def test_seater_creates_one_seat_and_reuses_it(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(next_refs=[LEAD])
    ensure = seater(bindings, port)

    first = await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        issue_id="ENG-9",
    )
    second = await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        issue_id="ENG-10",
    )

    # Duplicate activation reuses the exact bound identity.
    assert second.binding_id == first.binding_id
    assert len(port.created) == 1
    # INFRA-291 Slice B: the managed launch env always carries
    # CMUX_CLAUDE_HOOKS_DISABLED (no CMUX_CLAUDE_HOOK_CMUX_BIN here
    # since this seater is composed with neither `cmux_cli` nor an
    # `environ` carrying CMUX_BUNDLED_CLI_PATH).
    assert port.created[0]["env"] == {
        "CLAUDE_CONFIG_DIR": "/profiles/max-a",
        "CMUX_CLAUDE_HOOKS_DISABLED": "1",
        "VITEST_BROWSER_TRACE": "off",
    }
    assert port.resumes == [
        (LEAD, f"claude --resume {SESSION} {SKIP_PERMISSIONS_FLAG}")
    ]
    # The displayed issue follows dispatch; the durable binding does not.
    # (Filtered to "issue" statuses: this project configures no cmux
    # group, so the launch above also sets INFRA-459's own best-effort
    # "cmux_group" marker -- a separate, unrelated concern.)
    assert [s for s in port.statuses if s[1] == "issue"] == [
        (LEAD.workspace_uuid, "issue", "ENG-9"),
        (LEAD.workspace_uuid, "issue", "ENG-10"),
    ]
    # Write-ahead activation journals ownership of the created workspace
    # before it is promoted to the active seat.
    assert event_types(database) == [
        "cmux_binding.residual",
        "cmux_binding.bound",
    ]


@pytest.mark.asyncio
async def test_managed_launch_env_prefers_the_configured_cmux_cli(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-291 Slice B: CMUX_CLAUDE_HOOK_CMUX_BIN resolves the
    caller's own configured ``cmux.cli[0]`` first -- even when the
    inherited environment also carries CMUX_BUNDLED_CLI_PATH."""

    port = FakePort(next_refs=[LEAD])
    ensure = seater(
        bindings,
        port,
        cmux_cli="/opt/configured/cmux",
        environ={"CMUX_BUNDLED_CLI_PATH": "/opt/bundled/cmux"},
    )

    await ensure.ensure(**demo_seat())

    [created] = port.created
    assert created["env"] == {
        "CLAUDE_CONFIG_DIR": "/profiles/max-a",
        "CMUX_CLAUDE_HOOKS_DISABLED": "1",
        "VITEST_BROWSER_TRACE": "off",
        "CMUX_CLAUDE_HOOK_CMUX_BIN": "/opt/configured/cmux",
    }


@pytest.mark.asyncio
async def test_managed_launch_env_falls_back_to_the_bundled_cli_path(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """No configured ``cmux_cli``: CMUX_CLAUDE_HOOK_CMUX_BIN falls back
    to CMUX_BUNDLED_CLI_PATH from the inherited environment -- verified
    live, cmux always leaves this variable in place for a surface even
    when the wrapper's own CMUX_CLAUDE_HOOK_CMUX_BIN export is
    suppressed."""

    port = FakePort(next_refs=[LEAD])
    ensure = seater(
        bindings,
        port,
        environ={"CMUX_BUNDLED_CLI_PATH": "/opt/bundled/cmux"},
    )

    await ensure.ensure(**demo_seat())

    [created] = port.created
    assert created["env"] == {
        "CLAUDE_CONFIG_DIR": "/profiles/max-a",
        "CMUX_CLAUDE_HOOKS_DISABLED": "1",
        "VITEST_BROWSER_TRACE": "off",
        "CMUX_CLAUDE_HOOK_CMUX_BIN": "/opt/bundled/cmux",
    }


@pytest.mark.asyncio
async def test_managed_launch_env_omits_the_bin_when_neither_source_resolves(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Neither `cmux_cli` nor CMUX_BUNDLED_CLI_PATH: the key is omitted
    entirely rather than published with a guessed or empty value -- the
    hook commands' own "${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}" shell
    fallback resolves "cmux" from PATH at hook-run time instead."""

    port = FakePort(next_refs=[LEAD])
    ensure = seater(bindings, port, environ={"UNRELATED": "x"})

    await ensure.ensure(**demo_seat())

    [created] = port.created
    assert created["env"] == {
        "CLAUDE_CONFIG_DIR": "/profiles/max-a",
        "CMUX_CLAUDE_HOOKS_DISABLED": "1",
        "VITEST_BROWSER_TRACE": "off",
    }
    assert "CMUX_CLAUDE_HOOK_CMUX_BIN" not in created["env"]


@pytest.mark.asyncio
async def test_a_seat_launch_turns_vitest_browser_tracing_off(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-610 (correction 8364c2c5 E): a seat's launch env turns
    Vitest browser tracing off even when the launching environment has
    it on, so no run inside the seat writes ``__traces__`` folders."""

    port = FakePort(next_refs=[LEAD])
    ensure = seater(bindings, port, environ={"VITEST_BROWSER_TRACE": "on"})

    await ensure.ensure(**demo_seat())

    [created] = port.created
    assert created["env"]["VITEST_BROWSER_TRACE"] == "off"


@pytest.mark.asyncio
async def test_activate_lead_seat_records_a_managed_launch_row(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Reviewer correction (packet 4): ``_activate_lead_seat`` -- the
    ONE managed launch boundary -- durably records the launch's env
    flags and settings hash to ``managed_launches``, keyed to the
    exact (cell, session, generation) the activation just produced, so
    ``hook_adoption.observe_hook_adoption`` has causal evidence to read
    back later. ``seat_pid`` stays NULL here (no live pid is available
    synchronously at this call)."""

    config_dir = tmp_path / "max-a-config"
    config_dir.mkdir()
    settings_path = config_dir / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")

    port = FakePort(next_refs=[LEAD])
    ensure = seater(
        bindings,
        port,
        profiles={"max-a": config_dir},
        cmux_cli="/opt/cmux/bin/cmux",
    )

    await ensure.ensure(**demo_seat())

    from hermes_orchestrator.managed_launches import newest_launch, settings_sha256

    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    launch = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=SESSION,
        generation=binding.generation,
    )
    assert launch is not None
    assert launch.seat_pid is None
    assert launch.hooks_disabled_env == "1"
    assert launch.cmux_hook_bin_env == "/opt/cmux/bin/cmux"
    assert launch.settings_sha256 == settings_sha256(settings_path)


@pytest.mark.asyncio
async def test_activate_lead_seat_freezes_the_canonical_workspace_before_the_create(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """INFRA-319 (Sol correction C09 round 3): the launch OWNS its
    workspace, so ``_activate_lead_seat`` resolves and freezes the
    canonical launch directory BEFORE the create and hands that one
    path to both cmux and the managed launch record. A symlinked launch
    location retargeted during the create (and so before the awaited
    resume/rename setup) moves neither: the workspace cmux was told to
    launch in and the recorded launch-owned cwd are both the target the
    symlink resolved to at the launch boundary, never the new one."""

    real = tmp_path / "workspace-real"
    other = tmp_path / "workspace-other"
    real.mkdir()
    other.mkdir()
    link = tmp_path / "workspace-link"
    link.symlink_to(real, target_is_directory=True)
    frozen = os.path.realpath(real)

    port = FakePort(next_refs=[LEAD])

    def _retarget_during_create(_title: str) -> None:
        link.unlink()
        link.symlink_to(other, target_is_directory=True)

    port.on_create = _retarget_during_create
    ensure = seater(bindings, port, project_paths={"demo": link})

    await ensure.ensure(**demo_seat())

    from hermes_orchestrator.managed_launches import newest_launch

    assert os.path.realpath(link) == os.path.realpath(other)
    [created] = port.created
    assert created["cwd"] == Path(frozen)
    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    launch = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=SESSION,
        generation=binding.generation,
    )
    assert launch is not None
    assert launch.launch_cwd == frozen
    assert launch.launch_pid is None
    assert launch.launch_create_time is None


@pytest.mark.asyncio
async def test_ordinary_launch_preserves_settings_hash_across_workspace_creation(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    from hermes_orchestrator.managed_launches import newest_launch, settings_sha256

    config_dir = tmp_path / "profile"
    config_dir.mkdir()
    settings_path = config_dir / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")
    launch_hash = settings_sha256(settings_path)

    class RewritingPort(FakePort):
        async def create_workspace(self, **kwargs):
            ref = await super().create_workspace(**kwargs)
            settings_path.write_text('{"theme":"dark"}', encoding="utf-8")
            return ref

    port = RewritingPort(next_refs=[LEAD])
    await seater(bindings, port, profiles={"max-a": config_dir}).ensure(**demo_seat())
    binding = bindings.active_lead("cell-demo")
    launch = newest_launch(
        database, cell_id="cell-demo", session_id=SESSION, generation=binding.generation
    )
    assert launch.settings_sha256 == launch_hash
    assert launch.settings_sha256 != settings_sha256(settings_path)


@pytest.mark.asyncio
async def test_activate_lead_seat_stores_a_resume_command_with_the_managed_prefix(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Reviewer correction (5c86b7d6 packet 3): the stored resume
    command a managed seat's activation writes must itself carry the
    managed environment -- ``respawn_surface`` has no separate env
    parameter, so a later respawn that simply resends this stored
    command can only carry the managed env if this string does. The
    ``managed_launches`` row this activation records also carries the
    EXACT same command, so ``hook_adoption``'s cross-check of recorded
    env flags against the actual command text passes for an ordinary
    launch too."""

    config_dir = tmp_path / "max-a-config"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text("{}", encoding="utf-8")

    port = FakePort(next_refs=[LEAD])
    ensure = seater(
        bindings,
        port,
        profiles={"max-a": config_dir},
        cmux_cli="/opt/cmux/bin/cmux",
    )

    await ensure.ensure(**demo_seat())

    [(ref, resume_command)] = port.resumes
    assert ref == LEAD
    assert resume_command.startswith(
        "env CMUX_CLAUDE_HOOKS_DISABLED=1 "
        "CMUX_CLAUDE_HOOK_CMUX_BIN=/opt/cmux/bin/cmux "
        "VITEST_BROWSER_TRACE=off claude --resume "
    )

    from hermes_orchestrator.managed_launches import newest_launch

    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    launch = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=SESSION,
        generation=binding.generation,
    )
    assert launch is not None
    assert launch.command == resume_command


@pytest.mark.asyncio
async def test_activate_lead_seat_stores_a_plain_resume_command_without_a_safe_cmux_bin(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """No safely-expressible ``CMUX_CLAUDE_HOOK_CMUX_BIN`` (the
    FakeProfileDirs default has no ``cmux_cli`` and no PATH fallback in
    ``environ``) -- the resume command stores exactly the plain form,
    unchanged from before this correction; the initial launch itself
    is never affected either way."""

    from hermes_orchestrator.cmux_surfaces import classic_resume_command

    port = FakePort(next_refs=[LEAD])
    ensure = seater(bindings, port)

    await ensure.ensure(**demo_seat())

    [(_ref, resume_command)] = port.resumes
    assert resume_command == classic_resume_command(SESSION, resume=True)


@pytest.mark.asyncio
async def test_activate_lead_seat_records_a_launch_even_without_a_readable_settings(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A managed launch whose profile config_dir does not exist on disk
    at all (the FakeProfileDirs default, ``/profiles/max-a``) still
    records a launch row -- ``settings_sha256`` is honestly ``None``
    rather than this failing the activation itself."""

    port = FakePort(next_refs=[LEAD])
    ensure = seater(bindings, port)

    await ensure.ensure(**demo_seat())

    from hermes_orchestrator.managed_launches import newest_launch

    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    launch = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=SESSION,
        generation=binding.generation,
    )
    assert launch is not None
    assert launch.settings_sha256 is None
    assert launch.hooks_disabled_env == "1"


@pytest.mark.asyncio
async def test_reconciler_restart_recovery_shares_the_same_managed_env(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """The restart-recovery launch boundary
    (``CmuxSurfaceReconciler``/``_replace_missing_surface``) is the
    SAME managed launch as fresh seating -- its env carries the exact
    same variables, resolved with the exact same precedence."""

    prompt = Path("/runtime/prompts/claude-lead.md")
    port = FakePort(next_refs=[FRESH])
    bind_demo_lead(bindings)
    launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))
    trust = FakeTrustTrigger(verdict=TrustVerdict(confirmed=True))

    reconcile = reconciler(
        bindings,
        port,
        prompt_files={"development": prompt},
        channel_launch=launch,
        channel_trust=trust,
        cmux_cli="/opt/configured/cmux",
    )
    await reconcile.reconcile()

    [created] = port.created
    assert created["env"] == {
        "CLAUDE_CONFIG_DIR": "/profiles/max-a",
        "CMUX_CLAUDE_HOOKS_DISABLED": "1",
        "VITEST_BROWSER_TRACE": "off",
        "CMUX_CLAUDE_HOOK_CMUX_BIN": "/opt/configured/cmux",
    }


@pytest.mark.asyncio
async def test_reconciler_restart_recovery_honors_worker_strict_mcp_config(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-556 Token S4: ``worker_strict_mcp_config`` (off by default
    -- see ``test_reconciler_restart_recovery_shares_the_same_managed_env``
    above, which asserts the unchanged env/command shape with the flag
    unset) threads onto the restart-recovery command
    ``CmuxSurfaceReconciler`` composes when it is on.
    ``config.PolicyConfig.worker_strict_mcp_config`` drives it in
    production."""

    prompt = Path("/runtime/prompts/claude-lead.md")
    config_path = Path(f"/state/channels/{SESSION}.mcp.json")

    port = FakePort(next_refs=[FRESH])
    bind_demo_lead(bindings)
    reconcile = reconciler(
        bindings,
        port,
        prompt_files={"development": prompt},
        channel_launch=FakeChannelLaunch(config=config_path),
        channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
        worker_strict_mcp_config=True,
    )
    await reconcile.reconcile()

    [created] = port.created
    assert (
        f"--mcp-config {config_path} --strict-mcp-config "
        "--dangerously-load-development-channels server:harness-control"
    ) in created["command"]


@pytest.mark.asyncio
async def test_reconciler_restart_recovery_wraps_a_granted_cell(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-587: a granted cell recovered after a restart relaunches
    behind its seat-credential wrapper (naming the cell and the grant
    event id only), right before the claude launch."""

    import shlex

    from hermes_orchestrator.cmux import seat_credential_prefix
    from hermes_orchestrator.managed_launches import newest_launch

    composed: list[tuple[str, ...]] = []

    def resolve(cell: str, launch_id: str) -> tuple[str, ...] | None:
        if cell != "cell-demo":
            return None
        composed.append(
            seat_credential_prefix(
                repo_root=Path("/config-repo"),
                state_dir=Path("/state"),
                cell_id="cell-demo",
                grant_id="01234567-89ab-7cde-8f01-23456789abcd",
                launch_id=launch_id,
            )
        )
        return composed[-1]

    port = FakePort(next_refs=[FRESH])
    bind_demo_lead(bindings)
    reconcile = reconciler(
        bindings,
        port,
        channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
        seat_credential_prefix=resolve,
    )
    await reconcile.reconcile()

    [created] = port.created
    [wrapper] = composed
    command = str(created["command"])
    assert command.startswith(f"{shlex.join(wrapper)} claude ")
    # INFRA-587 critique B1: the wrapper's --launch names the very row
    # the reconciler records for this launch, so a refusal is keyed to
    # this attempt and never to an earlier row.
    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    launch = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=binding.session_id,
        generation=binding.generation,
    )
    assert launch is not None and launch.launch_id == wrapper[14]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in command
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in dict(created["env"] or {})


@pytest.mark.asyncio
async def test_reconciler_records_a_seat_lost_when_its_grant_cannot_be_read(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Correction 760829dc packet 11(5): a grant-resolver failure during
    restart recovery is the same fail-closed outcome as any other launch
    composition failure -- the seat is recorded lost, no surface is
    created, and the reconciler itself does not raise."""

    def unreadable(_cell: str, *_launch: str) -> tuple[str, ...] | None:
        raise OSError("state database missing")

    port = FakePort(next_refs=[FRESH])
    binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=LEAD,
    )
    reconcile = reconciler(
        bindings,
        port,
        channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
        seat_credential_prefix=unreadable,
    )

    await reconcile.reconcile()

    assert port.created == []
    assert bindings.get(binding.binding_id).state == "lost"


@pytest.mark.asyncio
async def test_seater_retires_the_old_seat_on_session_rotation(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(
        next_refs=[LEAD, FRESH],
        workspace_group_list=[
            CmuxWorkspaceGroup(
                name="demo",
                ref="workspace_group:demo",
                anchor_workspace_ref=None,
                member_workspace_refs=(),
            )
        ],
    )
    ensure = seater(bindings, port)
    rotated = "88888888-8888-4888-8888-888888888888"

    first = await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
    )
    second = await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=rotated,
        profile_alias="max-a",
    )

    # The exact old workspace is closed before the seat leaves 'active';
    # only the rotated session's workspace remains live and bound.
    assert port.closed == [LEAD.workspace_uuid]
    assert port.live == {FRESH}
    assert bindings.get(first.binding_id).state == "closed"
    assert bindings.active_lead("cell-demo").binding_id == second.binding_id
    assert second.session_id == rotated
    assert second.generation == first.generation + 1
    # INFRA-459: every seat this project ever launches -- the original
    # and its in-place replacement alike -- joins the SAME project
    # group, and rotation never creates a sibling workspace outside it:
    # only the two workspaces this test ever created (LEAD, then its
    # replacement FRESH) were ever grouped, and only FRESH is still
    # live (LEAD's own workspace is confirmed closed above).
    assert port.groups == [
        (LEAD.workspace_uuid, "workspace_group:demo"),
        (FRESH.workspace_uuid, "workspace_group:demo"),
    ]
    assert port.resumes[-1] == (
        FRESH, f"claude --resume {rotated} {SKIP_PERMISSIONS_FLAG}"
    )
    assert event_types(database) == [
        "cmux_binding.residual",
        "cmux_binding.bound",
        "cmux_binding.closed",
        "cmux_binding.residual",
        "cmux_binding.bound",
    ]


@pytest.mark.asyncio
async def test_uncertain_rotation_close_holds_the_seat_residual(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(next_refs=[LEAD, FRESH])
    ensure = seater(bindings, port)
    rotated = "88888888-8888-4888-8888-888888888888"

    first = await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
    )
    port.fail["close_workspace"] = CmuxUnavailable("cmux command timed out")
    with pytest.raises(CmuxUnavailable):
        await ensure.ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=rotated,
            profile_alias="max-a",
        )

    # cmux never confirmed the close, so ownership evidence survives as a
    # residual binding and no replacement seat is created meanwhile.
    held = bindings.get(first.binding_id)
    assert held.state == "residual"
    assert held.workspace_uuid == LEAD.workspace_uuid
    assert bindings.active_lead("cell-demo") is None
    assert len(port.created) == 1
    assert event_types(database) == [
        "cmux_binding.residual",
        "cmux_binding.bound",
        "cmux_binding.residual",
    ]
    decision = gate(database, bindings, safe=True).decide()
    assert decision.clear is False
    assert "cell-demo:residual" in decision.blockers


@pytest.mark.asyncio
async def test_failed_resume_setup_closes_the_created_workspace(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(
        next_refs=[LEAD],
        fail={"set_surface_resume": CmuxUnavailable("cmux command timed out")},
    )

    with pytest.raises(CmuxUnavailable):
        await seater(bindings, port).ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-a",
        )

    # The half-activated workspace is compensated by exact identity; its
    # write-ahead row is closed and no live seat remains.
    assert port.closed == [LEAD.workspace_uuid]
    assert port.live == set()
    assert bindings.active_lead("cell-demo") is None
    assert bindings.residual() == ()
    assert event_types(database) == [
        "cmux_binding.residual",
        "cmux_binding.closed",
    ]


@pytest.mark.asyncio
async def test_failed_resume_and_uncertain_close_record_a_residual(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(
        next_refs=[LEAD],
        fail={
            "set_surface_resume": CmuxUnavailable("cmux command timed out"),
            "close_workspace": CmuxUnavailable("cmux command timed out"),
        },
    )

    with pytest.raises(CmuxUnavailable):
        await seater(bindings, port).ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-a",
        )

    # Compensation itself failed: the created workspace stays durably
    # owned as a residual binding for startup reconciliation.
    residuals = bindings.residual()
    assert [held.workspace_uuid for held in residuals] == [LEAD.workspace_uuid]
    assert residuals[0].session_id == SESSION
    assert residuals[0].cell_id == "cell-demo"
    assert bindings.active_lead("cell-demo") is None
    assert event_types(database) == ["cmux_binding.residual"]
    decision = gate(database, bindings, safe=True).decide()
    assert decision.clear is False
    assert "cell-demo:residual" in decision.blockers


@pytest.mark.asyncio
async def test_failed_durable_bind_closes_the_created_workspace(
    database: Database,
    bindings: CmuxSurfaceBindings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakePort(next_refs=[LEAD])

    def explode(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("durable bind failed")

    monkeypatch.setattr(bindings, "activate_residual", explode)
    with pytest.raises(RuntimeError, match="durable bind failed"):
        await seater(bindings, port).ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-a",
        )

    # No untracked workspace remains after the durable bind failure: the
    # write-ahead row kept ownership until the compensating close.
    assert port.closed == [LEAD.workspace_uuid]
    assert port.live == set()
    assert bindings.active_lead("cell-demo") is None
    assert bindings.residual() == ()
    assert event_types(database) == [
        "cmux_binding.residual",
        "cmux_binding.closed",
    ]


@pytest.mark.asyncio
async def test_seater_creates_nothing_for_an_unknown_profile(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakePort(next_refs=[LEAD])
    ensure = seater(bindings, port, profiles={})

    seat = await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
    )

    assert seat is None
    assert port.created == []
    assert bindings.active_lead("cell-demo") is None


def record_demo_residual(
    bindings: CmuxSurfaceBindings, ref: CmuxSurfaceRef = LEAD
) -> object:
    return bindings.record_residual(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=ref,
        reason="activation_close_uncertain",
    )


@pytest.mark.asyncio
async def test_startup_reclaims_live_residual_workspaces(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    residual = record_demo_residual(bindings)
    port = FakePort(live={LEAD})

    report = await reconciler(bindings, port).reconcile()

    # The exact residual workspace is closed and its lifecycle journaled.
    assert report.reclaimed == (residual.binding_id,)
    assert port.closed == [LEAD.workspace_uuid]
    assert bindings.get(residual.binding_id).state == "closed"
    assert bindings.residual() == ()
    assert event_types(database) == [
        "cmux_binding.residual",
        "cmux_binding.closed",
    ]


@pytest.mark.asyncio
async def test_vanished_residual_workspace_is_recorded_lost(
    bindings: CmuxSurfaceBindings,
) -> None:
    residual = record_demo_residual(bindings)
    port = FakePort()

    report = await reconciler(bindings, port).reconcile()

    assert report.lost == (residual.binding_id,)
    assert bindings.get(residual.binding_id).state == "lost"
    assert port.closed == []


@pytest.mark.asyncio
async def test_uncertain_residual_close_stays_residual(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    residual = record_demo_residual(bindings)
    port = FakePort(
        live={LEAD},
        fail={"close_workspace": CmuxUnavailable("cmux command timed out")},
    )

    report = await reconciler(bindings, port).reconcile()

    # The close is still unconfirmed: ownership evidence stays residual,
    # hibernation stays blocked, and the next startup retries.
    assert report.available is True
    assert report.completed is False
    assert bindings.get(residual.binding_id).state == "residual"
    decision = gate(database, bindings, safe=True).decide()
    assert decision.clear is False


@pytest.mark.asyncio
async def test_failed_replacement_resume_setup_compensates_the_workspace(
    bindings: CmuxSurfaceBindings,
) -> None:
    first = bind_demo_lead(bindings)
    port = FakePort(
        next_refs=[FRESH],
        fail={"set_surface_resume": CmuxUnavailable("cmux command timed out")},
    )

    report = await reconciler(bindings, port).reconcile()

    # The replacement workspace is compensated and the original binding is
    # left active and recoverable; daemon startup is never aborted.
    assert report.completed is False
    assert port.closed == [FRESH.workspace_uuid]
    assert bindings.active_lead("cell-demo").binding_id == first.binding_id
    assert bindings.residual() == ()


@pytest.mark.asyncio
async def test_post_ping_surface_check_failure_leaves_binding_untouched(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    binding = bind_demo_lead(bindings)
    port = FakePort(fail={"surface_alive": CmuxUnavailable("cmux command timed out")})

    report = await reconciler(bindings, port).reconcile()

    assert report.available is True
    assert report.completed is False
    assert bindings.get(binding.binding_id).state == "active"
    assert port.created == []
    assert event_types(database) == ["cmux_binding.bound"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        CmuxAccessDenied("cmux socket denied this process"),
        CmuxUnavailable("cmux command timed out"),
        CmuxProtocolError("cmux did not return a workspace identity"),
    ],
)
async def test_post_ping_replacement_failures_never_escape(
    bindings: CmuxSurfaceBindings, error: CmuxError
) -> None:
    binding = bind_demo_lead(bindings)
    port = FakePort(fail={"create_workspace": error})

    report = await reconciler(bindings, port).reconcile()

    # Denial, timeout, and protocol failure after a successful ping all
    # stay inside the optional cmux boundary; the binding stays active
    # and recoverable for the next reconciliation.
    assert report.available is True
    assert report.completed is False
    assert bindings.get(binding.binding_id).state == "active"


def test_residual_seat_blocks_hibernation(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database)
    bind_demo_lead(bindings)
    record_demo_residual(bindings, FRESH)

    decision = gate(database, bindings, safe=True).decide()

    assert decision.clear is False
    assert decision.blockers == ("cell-demo:residual",)


@pytest.mark.asyncio
async def test_ensure_refuses_replacement_while_residual_unresolved(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(next_refs=[LEAD, FRESH])
    ensure = seater(bindings, port)
    rotated = "88888888-8888-4888-8888-888888888888"

    await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
    )
    port.fail["close_workspace"] = CmuxUnavailable("cmux command timed out")
    with pytest.raises(CmuxUnavailable):
        await ensure.ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=rotated,
            profile_alias="max-a",
        )

    # The residual close is still unconfirmed, so a re-dispatch before
    # reconciliation must not seat a replacement workspace.
    with pytest.raises(CmuxUnavailable):
        await ensure.ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=rotated,
            profile_alias="max-a",
        )

    assert len(port.created) == 1
    assert len(bindings.residual()) == 1
    assert bindings.active_lead("cell-demo") is None
    decision = gate(database, bindings, safe=True).decide()
    assert decision.clear is False
    assert "cell-demo:residual" in decision.blockers


@pytest.mark.asyncio
async def test_resolved_residual_permits_exactly_one_replacement(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakePort(next_refs=[LEAD, FRESH])
    ensure = seater(bindings, port)
    rotated = "88888888-8888-4888-8888-888888888888"

    await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
    )
    port.fail["close_workspace"] = CmuxUnavailable("cmux command timed out")
    with pytest.raises(CmuxUnavailable):
        await ensure.ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=rotated,
            profile_alias="max-a",
        )
    del port.fail["close_workspace"]

    report = await reconciler(bindings, port).reconcile()
    seat = await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=rotated,
        profile_alias="max-a",
    )

    # Reconciliation closed the exact residual workspace; the following
    # dispatch seats exactly one replacement.
    assert len(report.reclaimed) == 1
    assert port.closed == [LEAD.workspace_uuid]
    assert len(port.created) == 2
    assert seat is not None and seat.ref == FRESH
    assert bindings.residual() == ()
    assert port.live == {FRESH}


@pytest.mark.asyncio
async def test_repeated_dispatches_never_accumulate_workspaces(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakePort(next_refs=[LEAD, FRESH])
    ensure = seater(bindings, port)
    rotated = "88888888-8888-4888-8888-888888888888"

    await ensure.ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
    )
    port.fail["close_workspace"] = CmuxUnavailable("cmux command timed out")
    for _ in range(3):
        with pytest.raises(CmuxUnavailable):
            await ensure.ensure(
                project_key="demo",
                cell_id="cell-demo",
                session_id=rotated,
                profile_alias="max-a",
            )

    # However often dispatch retries, the cell owns at most the one
    # unresolved workspace: no active-plus-residual accumulation.
    assert len(port.created) == 1
    assert port.live == {LEAD}
    assert len(bindings.residual()) == 1
    assert bindings.active_lead("cell-demo") is None


def test_replace_is_atomic_when_successor_insert_fails(
    database: Database,
) -> None:
    import sqlite3

    bindings = CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
        ids=lambda: "binding-1",
    )
    first = bind_demo_lead(bindings)

    with pytest.raises(sqlite3.IntegrityError):
        bindings.replace(first.binding_id, FRESH, reason="surface_missing")

    # The duplicate successor id failed the insert; the old generation's
    # stale transition rolled back with it, so ownership is never lost.
    assert bindings.get(first.binding_id).state == "active"
    assert bindings.active_lead("cell-demo").binding_id == first.binding_id
    assert event_types(database) == ["cmux_binding.bound"]


@pytest.mark.asyncio
async def test_interrupted_replacement_recovers_one_seat(
    bindings: CmuxSurfaceBindings,
) -> None:
    # Durable state as a crash would leave it: the old seat is still
    # active (its workspace already gone), and the created replacement is
    # live but only write-ahead owned — never promoted.
    old = bind_demo_lead(bindings)
    bindings.record_residual(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=FRESH,
        reason="activation_pending",
    )
    port = FakePort(live={FRESH}, next_refs=[THIRD])
    # Sol correction c5600e31: restart recovery fails closed on channel
    # trust; a confirming trigger keeps this test focused on the
    # write-ahead reclaim mechanics it exercises.
    trust = FakeTrustTrigger(verdict=TrustVerdict(confirmed=True))

    report = await reconciler(bindings, port, channel_trust=trust).reconcile()

    # Startup reconciliation closes the write-ahead workspace by exact
    # identity and reseats the still-active old generation once: one
    # owned seat, no orphaned workspace.
    assert len(report.reclaimed) == 1
    assert port.closed == [FRESH.workspace_uuid]
    assert bindings.get(old.binding_id).state == "stale"
    successor = bindings.active_lead("cell-demo")
    assert successor.ref == THIRD
    assert report.replaced == (successor.binding_id,)
    assert bindings.residual() == ()
    assert port.live == {THIRD}


def demo_seat(cell_id: str = "cell-demo", session_id: str = SESSION) -> dict:
    return {
        "project_key": "demo",
        "cell_id": cell_id,
        "session_id": session_id,
        "profile_alias": "max-a",
    }


def seed_unrelated_workspace(port: FakePort) -> None:
    """A live workspace Hermes never created, with a look-alike title."""

    port.live.add(THIRD)
    port.titles[THIRD.workspace_uuid] = "demo lead"


@pytest.mark.asyncio
async def test_activation_intent_is_durable_before_the_external_create(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakePort(next_refs=[LEAD])
    observed: list[tuple[tuple, str]] = []
    port.on_create = lambda title: observed.append((bindings.pending_intents(), title))

    seat = await seater(bindings, port).ensure(**demo_seat())

    # At the instant the external create ran, the intent was already
    # committed and its unique identity travelled inside the requested
    # title, so no crash after this point can orphan the workspace.
    [(pending, title)] = observed
    assert len(pending) == 1
    assert pending[0].state == "pending"
    assert pending[0].title_marker in title
    assert title.startswith("[demo] Builder")
    # The same durable marker resolves a cmux short mutation
    # acknowledgement to exactly one workspace inside the adapter.
    assert port.created[0]["resolve_marker"] == pending[0].title_marker
    # Successful activation binds the returned identities to that exact
    # intent and drops the cosmetic marker from the visible title.
    bound = bindings.get_intent(pending[0].intent_id)
    assert bound.state == "bound"
    assert bound.binding_id == seat.binding_id
    assert bindings.pending_intents() == ()
    assert port.titles[LEAD.workspace_uuid] == "[demo] Builder"


@pytest.mark.asyncio
async def test_interruption_after_create_returns_recovers_exact_workspace(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(next_refs=[LEAD], crash="after_create")
    seed_unrelated_workspace(port)

    with pytest.raises(SimulatedCrash):
        await seater(bindings, port).ensure(**demo_seat())

    # The crash window's durable truth: a live workspace whose returned
    # identities were never recorded, no binding row at all, and the
    # write-ahead intent as the only evidence. Hibernation must wait.
    assert bindings.active_lead("cell-demo") is None
    assert bindings.residual() == ()
    [intent] = bindings.pending_intents()
    decision = gate(database, bindings, safe=True).decide()
    assert decision.clear is False
    assert "cell-demo:activation_intent" in decision.blockers

    port.crash = None
    report = await reconciler(bindings, port).reconcile()

    # Restart reconciliation correlates through the intent's unique title
    # marker: the exact created workspace is reclaimed, the unrelated
    # look-alike stays untouched, and nothing remains pending.
    assert report.intents_reclaimed == (intent.intent_id,)
    assert port.closed == [LEAD.workspace_uuid]
    assert port.live == {THIRD}
    assert bindings.pending_intents() == ()
    assert intent_event_types(database) == [
        "cmux_intent.recorded",
        "cmux_intent.reclaimed",
    ]
    assert gate(database, bindings, safe=True).decide().clear is True


@pytest.mark.asyncio
async def test_interruption_before_create_adopts_no_unrelated_workspace(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(next_refs=[LEAD], crash="before_create")
    seed_unrelated_workspace(port)

    with pytest.raises(SimulatedCrash):
        await seater(bindings, port).ensure(**demo_seat())

    assert port.created == []
    [intent] = bindings.pending_intents()

    port.crash = None
    report = await reconciler(bindings, port).reconcile()

    # No live workspace carries this intent's identity, so the intent is
    # aborted without closing or adopting anything.
    assert report.intents_aborted == (intent.intent_id,)
    assert report.intents_reclaimed == ()
    assert port.closed == []
    assert port.live == {THIRD}
    assert bindings.pending_intents() == ()
    assert intent_event_types(database) == [
        "cmux_intent.recorded",
        "cmux_intent.aborted",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("crash_point", ["before_create", "after_create"])
async def test_repeated_reconciliation_after_interruption_is_idempotent(
    bindings: CmuxSurfaceBindings, crash_point: str
) -> None:
    port = FakePort(next_refs=[LEAD, FRESH], crash=crash_point)
    ensure = seater(bindings, port)

    with pytest.raises(SimulatedCrash):
        await ensure.ensure(**demo_seat())
    port.crash = None

    first = await reconciler(bindings, port).reconcile()
    closed_after_first = list(port.closed)
    second = await reconciler(bindings, port).reconcile()

    # The second pass finds nothing pending and mutates nothing.
    assert len(first.intents_reclaimed) + len(first.intents_aborted) == 1
    assert second.intents_reclaimed == () and second.intents_aborted == ()
    assert port.closed == closed_after_first

    seat = await ensure.ensure(**demo_seat())

    # After either interruption point, at most one active seat results.
    assert seat is not None and seat.state == "active"
    assert bindings.active_lead("cell-demo").binding_id == seat.binding_id
    assert port.live == {seat.ref}
    assert bindings.pending_intents() == ()
    assert bindings.residual() == ()


@pytest.mark.asyncio
async def test_dispatch_retry_reclaims_the_unbound_workspace_first(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakePort(next_refs=[LEAD, FRESH], crash="after_create")
    ensure = seater(bindings, port)

    with pytest.raises(SimulatedCrash):
        await ensure.ensure(**demo_seat())
    port.crash = None

    seat = await ensure.ensure(**demo_seat())

    # A same-process retry resolves the pending intent before creating a
    # replacement: the orphaned workspace is closed by exact identity and
    # the cell never operates two live seats.
    assert port.closed == [LEAD.workspace_uuid]
    assert seat is not None and seat.ref == FRESH
    assert port.live == {FRESH}
    assert bindings.pending_intents() == ()


@pytest.mark.asyncio
async def test_uncertain_intent_reclaim_stays_pending(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(next_refs=[LEAD], crash="after_create")
    with pytest.raises(SimulatedCrash):
        await seater(bindings, port).ensure(**demo_seat())
    port.crash = None
    port.fail["close_workspace"] = CmuxUnavailable("cmux command timed out")

    report = await reconciler(bindings, port).reconcile()

    # cmux never confirmed the close: the intent stays pending — still
    # owned, still blocking hibernation — and the next startup retries.
    assert report.available is True
    assert report.completed is False
    assert report.intents_reclaimed == ()
    assert len(bindings.pending_intents()) == 1
    decision = gate(database, bindings, safe=True).decide()
    assert decision.clear is False
    assert "cell-demo:activation_intent" in decision.blockers


def test_pending_intent_blocks_hibernation(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database)
    bind_demo_lead(bindings)
    bindings.record_intent(**demo_seat())

    decision = gate(database, bindings, safe=True).decide()

    assert decision.clear is False
    assert "cell-demo:activation_intent" in decision.blockers


@pytest.mark.asyncio
async def test_ambiguous_marker_matches_close_nothing_and_stay_pending(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(next_refs=[LEAD], crash="after_create")
    with pytest.raises(SimulatedCrash):
        await seater(bindings, port).ensure(**demo_seat())
    port.crash = None
    [intent] = bindings.pending_intents()
    # A second live workspace carries the same exact marker (operator
    # duplication or copied metadata): the intent's single create can no
    # longer prove which workspace it owns.
    port.live.add(FRESH)
    port.titles[FRESH.workspace_uuid] = port.titles[LEAD.workspace_uuid]

    first = await reconciler(bindings, port).reconcile()
    second = await reconciler(bindings, port).reconcile()

    # Ambiguous ownership fails closed: neither workspace is closed, the
    # intent stays pending for operator resolution, hibernation stays
    # blocked, and both passes surface the ambiguity as incomplete.
    for report in (first, second):
        assert report.available is True
        assert report.completed is False
        assert report.intents_ambiguous == (intent.intent_id,)
        assert report.intents_reclaimed == ()
        assert report.intents_aborted == ()
    assert port.closed == []
    assert port.live == {LEAD, FRESH}
    assert bindings.get_intent(intent.intent_id).state == "pending"
    decision = gate(database, bindings, safe=True).decide()
    assert decision.clear is False
    assert "cell-demo:activation_intent" in decision.blockers


@pytest.mark.asyncio
async def test_operator_resolved_ambiguity_reclaims_the_single_match(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakePort(next_refs=[LEAD], crash="after_create")
    with pytest.raises(SimulatedCrash):
        await seater(bindings, port).ensure(**demo_seat())
    port.crash = None
    [intent] = bindings.pending_intents()
    port.live.add(FRESH)
    port.titles[FRESH.workspace_uuid] = port.titles[LEAD.workspace_uuid]

    ambiguous = await reconciler(bindings, port).reconcile()
    # The operator resolves the ambiguity by closing the duplicate; the
    # remaining single exact match is again provably this intent's.
    port.live.discard(FRESH)
    resolved = await reconciler(bindings, port).reconcile()

    assert ambiguous.intents_ambiguous == (intent.intent_id,)
    assert resolved.intents_ambiguous == ()
    assert resolved.intents_reclaimed == (intent.intent_id,)
    assert port.closed == [LEAD.workspace_uuid]
    assert bindings.pending_intents() == ()


@pytest.mark.asyncio
async def test_ambiguous_intent_refuses_a_replacement_seat(
    bindings: CmuxSurfaceBindings,
) -> None:
    from hermes_orchestrator.cmux_surfaces import CmuxBindingConflict

    port = FakePort(next_refs=[LEAD, FRESH], crash="after_create")
    ensure = seater(bindings, port)
    with pytest.raises(SimulatedCrash):
        await ensure.ensure(**demo_seat())
    port.crash = None
    port.live.add(THIRD)
    port.titles[THIRD.workspace_uuid] = port.titles[LEAD.workspace_uuid]

    # A dispatch retry must not close either candidate nor seat a
    # replacement while ownership is ambiguous.
    with pytest.raises(CmuxBindingConflict):
        await ensure.ensure(**demo_seat())

    assert port.closed == []
    assert len(port.created) == 1
    assert port.live == {LEAD, THIRD}
    assert len(bindings.pending_intents()) == 1
    assert bindings.active_lead("cell-demo") is None


@pytest.mark.asyncio
async def test_marker_superstrings_and_substrings_never_match(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(next_refs=[LEAD], crash="before_create")
    with pytest.raises(SimulatedCrash):
        await seater(bindings, port).ensure(**demo_seat())
    port.crash = None
    [intent] = bindings.pending_intents()
    marker = intent.title_marker
    # Titles carrying the marker only embedded in a longer token, or a
    # marker whose identity merely starts with this intent's id, are not
    # this intent's workspace.
    port.live.update({FRESH, THIRD})
    port.titles[FRESH.workspace_uuid] = f"demo lead x{marker}y"
    port.titles[THIRD.workspace_uuid] = f"demo lead {marker[:-1]}-suffix]"

    report = await reconciler(bindings, port).reconcile()

    # No exact match exists, so the intent aborts and neither look-alike
    # workspace is touched.
    assert report.intents_aborted == (intent.intent_id,)
    assert report.intents_ambiguous == ()
    assert port.closed == []
    assert port.live == {FRESH, THIRD}
    assert bindings.pending_intents() == ()


def test_intent_binds_only_once_and_never_revives(
    bindings: CmuxSurfaceBindings,
) -> None:
    from hermes_orchestrator.cmux_surfaces import CmuxBindingConflict

    intent = bindings.record_intent(**demo_seat())
    bound = bindings.bind_intent(intent.intent_id, ref=LEAD)

    assert bound.state == "residual"
    assert bound.ref == LEAD
    assert bindings.get_intent(intent.intent_id).binding_id == (bound.binding_id)
    # A resolved intent can never bind again, be aborted, or be
    # reclaimed: the durable operation identity is single-use.
    with pytest.raises(CmuxBindingConflict):
        bindings.bind_intent(intent.intent_id, ref=FRESH)
    with pytest.raises(CmuxBindingConflict):
        bindings.abort_intent(intent.intent_id, reason="late")
    with pytest.raises(CmuxBindingConflict):
        bindings.reclaim_intent(
            intent.intent_id,
            workspace_uuids=(LEAD.workspace_uuid,),
            reason="late",
        )


class TestClassicSeats:
    def test_classic_resume_command_adds_the_project_lead_contract(self) -> None:
        from hermes_orchestrator.cmux_surfaces import classic_resume_command

        prompt = Path("/runtime/prompts/claude-lead.md")

        assert classic_resume_command(
            SESSION, resume=False, prompt_file=prompt
        ) == (
            f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG} "
            f"--append-system-prompt-file {prompt}"
        )
        with pytest.raises(CmuxBindingConflict):
            classic_resume_command(
                SESSION,
                resume=False,
                prompt_file=Path("/runtime/operator-supplied.md"),
            )

    def test_classic_resume_command_is_sanitized(self) -> None:
        from hermes_orchestrator.cmux_surfaces import classic_resume_command

        assert classic_resume_command(SESSION, resume=True) == (
            f"claude --resume {SESSION} {SKIP_PERMISSIONS_FLAG}"
        )
        assert classic_resume_command(SESSION, resume=False) == (
            f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
        )
        with pytest.raises(ValueError):
            classic_resume_command("nonsense; rm -rf /", resume=True)

    @pytest.mark.asyncio
    async def test_classic_seat_runs_the_tui_and_records_evidence(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        port = FakePort(next_refs=[LEAD])

        seat = await seater(bindings, port).ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert seat is not None
        [created] = port.created
        # The pane runs exactly the sanitized native TUI command, and it
        # carries the fixed INFRA-197 flag immediately after the UUID.
        assert created["command"] == (
            f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
        )
        assert bindings.is_classic(seat.binding_id, SESSION) is True
        # The restore path still carries the sanitized resume command,
        # itself carrying the fixed flag.
        assert port.resumes == [
            (LEAD, f"claude --resume {SESSION} {SKIP_PERMISSIONS_FLAG}")
        ]

    @pytest.mark.asyncio
    async def test_arbitrary_classic_commands_are_refused_before_create(
        self, bindings: CmuxSurfaceBindings
    ) -> None:
        port = FakePort(next_refs=[LEAD])
        rogue = "88888888-8888-4888-8888-888888888888"

        for command in (
            "claude --resume abc; rm -rf /",
            "claude -p --output-format=stream-json",
            f"claude --resume {rogue} {SKIP_PERMISSIONS_FLAG}",
            f"bash -c 'claude --resume {SESSION} {SKIP_PERMISSIONS_FLAG}'",
            # The pre-INFRA-197 shape for the exact right session is no
            # longer sufficient: the fixed flag is now mandatory, not
            # optional, so a command missing it must still refuse.
            f"claude --session-id {SESSION}",
            # Nor can a caller supply anything in place of the fixed
            # literal, or repeat/relocate it.
            f"claude --session-id {SESSION} --dangerously-skip-something-else",
            (
                f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG} "
                f"{SKIP_PERMISSIONS_FLAG}"
            ),
        ):
            with pytest.raises(CmuxBindingConflict):
                await seater(bindings, port).ensure(
                    **demo_seat(), classic_command=command
                )
        assert port.created == []

    @pytest.mark.asyncio
    async def test_failed_auth_probe_refuses_the_seat_before_create(
        self, bindings: CmuxSurfaceBindings
    ) -> None:
        from hermes_orchestrator.cmux_surfaces import (
            CmuxLeadSeater,
            SeatAuthRefused,
        )

        port = FakePort(next_refs=[LEAD])
        probed: list[str] = []

        def probe(alias: str) -> bool:
            probed.append(alias)
            return False

        ensure = CmuxLeadSeater(
            bindings=bindings,
            port=port,
            project_paths={"demo": Path("/repos/demo")},
            profile_dirs=FakeProfileDirs({"max-a": Path("/profiles/max-a")}),
            auth_probe=probe,
        )

        with pytest.raises(SeatAuthRefused):
            await ensure.ensure(
                **demo_seat(),
                classic_command=(
                    f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
                ),
            )

        # The read-only probe ran under the leased profile and nothing
        # was created or launched for the unproven account.
        assert probed == ["max-a"]
        assert port.created == []
        assert bindings.active_lead("cell-demo") is None


def _variant_settings(
    tmp_path_factory: pytest.TempPathFactory,
    *,
    prompt_text: str,
    model: str,
    required_skills: tuple[str, ...] = (),
    optional_skills: tuple[str, ...] = (),
    goal: str = "",
) -> object:
    """A freestanding, real configured repo (own tmp dir, own
    ``config/roles.yaml``) so two variants can each bind a genuinely
    different implementer package (distinct prompt text, model, goal,
    and ordered skills) -- independent of the ``configured_repo``/
    ``database`` fixtures' own ``tmp_path``, which this file's
    ``database`` fixture already uses.
    """

    from hermes_orchestrator.config import load_settings

    repo_root = tmp_path_factory.mktemp("launch-variant-repo")
    state_dir = repo_root / "state"
    config = repo_root / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {repo_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    skills_lines = ""
    if required_skills:
        skills_lines += (
            "      required_skills: ["
            + ", ".join(required_skills)
            + "]\n"
        )
    if optional_skills:
        skills_lines += (
            "      optional_skills: ["
            + ", ".join(optional_skills)
            + "]\n"
        )
    goal_line = f"      goal: {goal}\n" if goal else ""
    (config / "roles.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    implementer:\n"
        f"      model: {model}\n"
        f"{skills_lines}"
        f"{goal_line}",
        encoding="utf-8",
    )
    prompts = repo_root / "prompts"
    prompts.mkdir()
    for name in ("claude-lead.md", "claude-harness.md", "codex-merger.md"):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
    (prompts / "claude-lead.md").write_text(prompt_text, encoding="utf-8")
    return load_settings(repo_root, state_dir)


class TestLaunchPackageConsumption:
    """INFRA-215 (role-packages plan Task 3): a seat bound to a role
    package launches its exact materialized instructions/model, in
    place of the legacy ``prompt_files`` lookup -- and a legacy/broken
    seat is unaffected or fails closed, never silently downgraded.
    """

    def test_grammar_accepts_model_and_materialized_instructions_path(self) -> None:
        from hermes_orchestrator.cmux_surfaces import classic_resume_command

        content_hash = "a" * 64
        path = Path(f"/state/packages/{content_hash}/instructions.md")

        command = classic_resume_command(
            SESSION, resume=False, prompt_file=path, model="fable"
        )

        assert command == (
            f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG} "
            f"--model fable --append-system-prompt-file {path}"
        )

    def test_grammar_refuses_invalid_model_and_non_hex_package_path(self) -> None:
        from hermes_orchestrator.cmux_surfaces import classic_resume_command

        with pytest.raises(CmuxBindingConflict):
            classic_resume_command(SESSION, resume=False, model="not a model!")
        with pytest.raises(CmuxBindingConflict):
            classic_resume_command(
                SESSION,
                resume=False,
                prompt_file=Path("/state/packages/not-hex/instructions.md"),
            )
        # A materialized path is only accepted under the exact
        # ``packages/<64-hex>/instructions.md`` shape -- a short hash is
        # refused just like an arbitrary caller-supplied path.
        with pytest.raises(CmuxBindingConflict):
            classic_resume_command(
                SESSION,
                resume=False,
                prompt_file=Path(f"/state/packages/{'a' * 63}/instructions.md"),
            )

    @pytest.mark.asyncio
    async def test_two_configured_implementer_variants_reach_the_launch_boundary(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        from hermes_orchestrator.launch_packages import (
            LaunchPackageMaterializer,
            render_instructions_document,
        )
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        store = RolePackageStore(database)
        variants = (
            (
                "# claude-lead.md\n\nVariant A instructions.\n",
                "fable",
                "cell-a",
                LEAD,
                ("superpowers:testing", "superpowers:git"),
                ("superpowers:refactor",),
                "ship variant A",
            ),
            (
                "# claude-lead.md\n\nVariant B instructions.\n",
                "fable-2",
                "cell-b",
                FRESH,
                ("superpowers:git", "superpowers:testing"),
                (),
                "ship variant B",
            ),
        )
        for (
            prompt_text,
            model,
            cell_id,
            ref,
            required_skills,
            optional_skills,
            goal,
        ) in variants:
            settings = _variant_settings(
                tmp_path_factory,
                prompt_text=prompt_text,
                model=model,
                required_skills=required_skills,
                optional_skills=optional_skills,
                goal=goal,
            )
            binder = SeatPackageBinder(
                store, settings=settings, prompt_resolver=resolve_prompt_file
            )
            bound = binder.bind_seat(cell_id, 1, "demo", "implementer")
            assert bound is not None
            materializer = LaunchPackageMaterializer(
                store, root=settings.state_dir / "packages"
            )

            port = FakePort(next_refs=[ref])
            ensure = seater(
                bindings,
                port,
                launch_packages=(
                    lambda seat_id, generation, m=materializer: m.for_seat(
                        seat_id, generation
                    )
                ),
                worker_generations=lambda seat_id, cid=cell_id: (
                    1 if seat_id == cid else None
                ),
            )

            binding = await ensure.ensure(
                **demo_seat(cell_id=cell_id),
                classic_command=(
                    f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
                ),
            )

            assert binding is not None
            expected_path = (
                settings.state_dir
                / "packages"
                / bound.content_hash
                / "instructions.md"
            )
            [created] = port.created
            assert created["command"] == (
                f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG} "
                f"--model {model} --append-system-prompt-file {expected_path}"
            )
            # The rendered document actually read by
            # ``--append-system-prompt-file`` carries the exact
            # instructions PLUS this variant's own goal and ordered
            # required/optional skills -- not just metadata on the
            # resolved LaunchPackage.
            expected_document = render_instructions_document(
                prompt_text,
                goal=goal,
                required_skills=required_skills,
                optional_skills=optional_skills,
            )
            rendered = expected_path.read_text(encoding="utf-8")
            assert rendered == expected_document
            assert goal in rendered
            if required_skills:
                first_index = rendered.index(f"1. {required_skills[0]}")
                second_index = rendered.index(f"2. {required_skills[1]}")
                assert first_index < second_index
            for skill in optional_skills:
                assert skill in rendered
            # The sanitized session acknowledgement: the seat's own
            # durable binding records the exact session this variant's
            # command carries.
            assert bindings.active_lead(cell_id).session_id == SESSION

    @pytest.mark.asyncio
    async def test_reseat_of_the_same_generation_replays_the_immutable_package(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nOriginal instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )
        generations: dict[str, int] = {"cell-demo": 1}

        port = FakePort(next_refs=[LEAD, FRESH, THIRD])
        ensure = seater(
            bindings,
            port,
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: generations.get(seat_id),
        )

        await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )
        original_path = (
            settings.state_dir / "packages" / bound.content_hash / "instructions.md"
        )
        assert port.created[0]["command"].endswith(
            f"--model fable --append-system-prompt-file {original_path}"
        )

        # Mutate the source out from under the binding: neither the
        # prompt file edit nor the config override may reach an already
        # bound generation.
        (settings.repo_root / "prompts" / "claude-lead.md").write_text(
            "# claude-lead.md\n\nMutated after binding.\n", encoding="utf-8"
        )
        (settings.repo_root / "config" / "roles.yaml").write_text(
            "projects:\n  demo:\n    implementer:\n      model: mutated-model\n",
            encoding="utf-8",
        )

        # A reseat (session rotates at the cmux layer) of the SAME
        # bound generation still launches the exact original,
        # immutable instructions/model.
        rotated_session = SESSION_2
        await ensure.ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=rotated_session,
            profile_alias="max-a",
            classic_command=(
                f"claude --session-id {rotated_session} {SKIP_PERMISSIONS_FLAG}"
            ),
        )
        assert port.created[-1]["command"] == (
            f"claude --session-id {rotated_session} {SKIP_PERMISSIONS_FLAG} "
            f"--model fable --append-system-prompt-file {original_path}"
        )

        # Binding a NEW generation to the mutated source, and reseating
        # once more with that generation now current, launches the new
        # package -- proving the immutability above was generation-
        # scoped, not a stuck cache.
        from hermes_orchestrator.config import load_settings

        mutated_settings = load_settings(settings.repo_root, settings.state_dir)
        mutated_binder = SeatPackageBinder(
            store, settings=mutated_settings, prompt_resolver=resolve_prompt_file
        )
        mutated_bound = mutated_binder.bind_seat("cell-demo", 2, "demo", "implementer")
        assert mutated_bound is not None
        assert mutated_bound.content_hash != bound.content_hash
        generations["cell-demo"] = 2

        second_rotation = "77777777-7777-4777-8777-aaaaaaaaaaaa"
        await ensure.ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=second_rotation,
            profile_alias="max-a",
            classic_command=(
                f"claude --session-id {second_rotation} {SKIP_PERMISSIONS_FLAG}"
            ),
        )
        mutated_path = (
            settings.state_dir
            / "packages"
            / mutated_bound.content_hash
            / "instructions.md"
        )
        assert port.created[-1]["command"] == (
            f"claude --session-id {second_rotation} {SKIP_PERMISSIONS_FLAG} "
            f"--model mutated-model --append-system-prompt-file {mutated_path}"
        )
        from hermes_orchestrator.launch_packages import render_instructions_document

        assert mutated_path.read_text(encoding="utf-8") == (
            render_instructions_document(
                "# claude-lead.md\n\nMutated after binding.\n",
                goal="",
                required_skills=(),
                optional_skills=(),
            )
        )

    @pytest.mark.asyncio
    async def test_unbound_seat_falls_back_to_prompt_files(
        self, database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
    ) -> None:
        from hermes_orchestrator.launch_packages import (
            LaunchPackageError,
            LaunchPackageMaterializer,
        )
        from hermes_orchestrator.role_packages import RolePackageStore

        materializer = LaunchPackageMaterializer(
            RolePackageStore(database), root=tmp_path / "packages"
        )

        def launch_packages(seat_id: str, generation: int) -> object | None:
            try:
                return materializer.for_seat(seat_id, generation)
            except LaunchPackageError as error:
                assert error.reason == "seat_unbound"
                return None

        prompt = tmp_path / "prompts" / "claude-lead.md"
        prompt.parent.mkdir(parents=True, exist_ok=True)
        prompt.write_text("# claude-lead.md\n\nLegacy instructions.\n")
        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            prompt_files={"development": prompt},
            launch_packages=launch_packages,
            worker_generations=lambda seat_id: 1,
        )

        await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        # A legacy/unmanaged seat with no role-package binding at all
        # composes exactly today's ``prompt_files`` command -- the
        # resolver's ``seat_unbound`` answer never reaches this command.
        assert port.created[0]["command"] == (
            f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG} "
            f"--append-system-prompt-file {prompt}"
        )

    @pytest.mark.asyncio
    async def test_broken_binding_fails_the_launch_closed(
        self, database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
    ) -> None:
        from hermes_orchestrator.launch_packages import (
            LaunchPackageError,
            LaunchPackageMaterializer,
        )
        from hermes_orchestrator.role_packages import (
            RolePackageSource,
            RolePackageStore,
            resolve_snapshot,
        )

        store = RolePackageStore(database)
        source = RolePackageSource(
            package_id="project-implementer-v1",
            role="implementer",
            instructions="# codex implementer\n",
            required_skills=(),
            optional_skills=(),
            goal="",
            policy={},
            binding={
                "runtime": "codex",
                "model": "fable",
                "capabilities": ["structured-control", "git-write", "merge"],
                "max_slices": 6,
            },
        )
        snapshot = resolve_snapshot(source)
        store.store(snapshot)
        store.bind("cell-demo", 1, snapshot)
        materializer = LaunchPackageMaterializer(store, root=tmp_path / "packages")

        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
        )

        with pytest.raises(LaunchPackageError) as excinfo:
            await ensure.ensure(
                **demo_seat(),
                classic_command=(
                    f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
                ),
            )

        assert excinfo.value.reason == "unsupported_runtime_adapter:codex"
        # Fail closed: no launch command, no seat.
        assert port.created == []
        assert bindings.active_lead("cell-demo") is None

    @pytest.mark.asyncio
    async def test_tampered_binding_fails_the_classic_launch_closed(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        """INFRA-215 integrity fix, boundary-level: a
        ``role_package_snapshots.canonical_json`` value tampered in
        place (its own ``content_hash`` column left untouched) must
        fail the classic (Implementer) launch boundary closed --
        ``snapshot_hash_mismatch`` -- with ZERO cmux launch calls and
        ZERO materialized files under an (empty/never-created)
        packages root, exactly like any other broken binding."""

        from hermes_orchestrator.launch_packages import (
            LaunchPackageError,
            LaunchPackageMaterializer,
        )
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nOriginal instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        # A packages root that has never been created -- proving a
        # refused materialization never creates it either.
        packages_root = settings.state_dir / "packages"
        assert not packages_root.exists()
        materializer = LaunchPackageMaterializer(store, root=packages_root)

        with database.transaction() as connection:
            connection.execute(
                "UPDATE role_package_snapshots SET canonical_json = "
                "'{\"schema\": 1, \"role\": \"implementer\", "
                "\"instructions\": \"tampered\", \"binding\": "
                "{\"runtime\": \"claude-code\", \"model\": \"tampered-model\"}}'"
            )

        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
        )

        with pytest.raises(LaunchPackageError) as excinfo:
            await ensure.ensure(
                **demo_seat(),
                classic_command=(
                    f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
                ),
            )

        assert excinfo.value.reason == "snapshot_hash_mismatch"
        # Fail closed: no launch command, no seat, no materialized file.
        assert port.created == []
        assert bindings.active_lead("cell-demo") is None
        assert not packages_root.exists()

    @pytest.mark.asyncio
    async def test_malformed_json_binding_fails_the_classic_launch_closed(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        """The same integrity boundary for malformed (but hash-VALID --
        the integrity check passes, and parsing is what fails)
        ``canonical_json``: refuses ``snapshot_unparseable``, with the
        SAME zero-launch, zero-materialized-file guarantee."""

        import hashlib

        from hermes_orchestrator.launch_packages import (
            LaunchPackageError,
            LaunchPackageMaterializer,
        )
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nOriginal instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        packages_root = settings.state_dir / "packages"
        assert not packages_root.exists()
        materializer = LaunchPackageMaterializer(store, root=packages_root)

        malformed = "not json"
        self_consistent_hash = hashlib.sha256(malformed.encode("utf-8")).hexdigest()
        connection = database._connection
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            with database.transaction() as txn:
                txn.execute(
                    "UPDATE role_package_snapshots SET canonical_json = ?, "
                    "content_hash = ? WHERE content_hash = ?",
                    (malformed, self_consistent_hash, bound.content_hash),
                )
                txn.execute(
                    "UPDATE seat_package_bindings SET content_hash = ? "
                    "WHERE seat_id = ? AND generation = ?",
                    (self_consistent_hash, "cell-demo", 1),
                )
        finally:
            connection.execute("PRAGMA foreign_keys = ON")

        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
        )

        with pytest.raises(LaunchPackageError) as excinfo:
            await ensure.ensure(
                **demo_seat(),
                classic_command=(
                    f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
                ),
            )

        assert excinfo.value.reason == "snapshot_unparseable"
        assert port.created == []
        assert bindings.active_lead("cell-demo") is None
        assert not packages_root.exists()

    @pytest.mark.asyncio
    async def test_restart_recovery_relaunches_the_bound_package(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nRestart-recovery instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        bind_demo_lead(bindings)
        port = FakePort(next_refs=[FRESH])
        launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))
        trust = FakeTrustTrigger(verdict=TrustVerdict(confirmed=True))

        report = await reconciler(
            bindings,
            port,
            channel_launch=launch,
            channel_trust=trust,
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
        ).reconcile()

        assert report.replaced != ()
        expected_path = (
            settings.state_dir / "packages" / bound.content_hash / "instructions.md"
        )
        [created] = port.created
        assert created["command"] == classic_channel_command(
            SESSION,
            resume=True,
            channel_config=Path(f"/state/channels/{SESSION}.mcp.json"),
            prompt_file=expected_path,
            model="fable",
        )


class TestProviderSessionReceipts:
    """INFRA-215 Slice A (Task 2; hardened per independent review of
    d20d06d): the classic implementer launch (``CmuxLeadSeater``/
    ``CmuxSurfaceReconciler``) records one durable
    ``provider_session.acknowledged`` receipt ONLY once the seat's live
    session is actually proven (a confirmed channel-trust verdict, or
    the auth-status probe's already-passed result for a channel-less
    launch) -- binding the launched session to the exact bound package
    origin, frozen across later config changes -- never on pane/
    workspace creation alone, and never at all for a legacy/unmanaged
    seat or a seat with no live-proof mechanism configured.
    """

    @pytest.mark.asyncio
    async def test_two_configured_implementer_variants_each_record_their_own_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        store = RolePackageStore(database)
        variants = (
            (
                "# claude-lead.md\n\nVariant A instructions.\n",
                "fable",
                "cell-a",
                LEAD,
                ("superpowers:testing", "superpowers:git"),
                ("superpowers:refactor",),
                "ship variant A",
            ),
            (
                "# claude-lead.md\n\nVariant B instructions.\n",
                "fable-2",
                "cell-b",
                FRESH,
                ("superpowers:git", "superpowers:testing"),
                (),
                "ship variant B",
            ),
        )
        for (
            prompt_text,
            model,
            cell_id,
            ref,
            required_skills,
            optional_skills,
            goal,
        ) in variants:
            settings = _variant_settings(
                tmp_path_factory,
                prompt_text=prompt_text,
                model=model,
                required_skills=required_skills,
                optional_skills=optional_skills,
                goal=goal,
            )
            binder = SeatPackageBinder(
                store, settings=settings, prompt_resolver=resolve_prompt_file
            )
            bound = binder.bind_seat(cell_id, 1, "demo", "implementer")
            assert bound is not None
            materializer = LaunchPackageMaterializer(
                store, root=settings.state_dir / "packages"
            )

            port = FakePort(next_refs=[ref])
            channel_launch = FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            )
            channel_trust = FakeTrustTrigger(verdict=TrustVerdict(confirmed=True))
            ensure = seater(
                bindings,
                port,
                channel_launch=channel_launch,
                channel_trust=channel_trust,
                launch_packages=(
                    lambda seat_id, generation, m=materializer: m.for_seat(
                        seat_id, generation
                    )
                ),
                worker_generations=lambda seat_id, cid=cell_id: (
                    1 if seat_id == cid else None
                ),
                provider_sessions=provider_sessions,
                software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
                session_acknowledger=_classic_acknowledger("11111111-2222-4333-8444-555555555555"),
            )

            binding = await ensure.ensure(
                **demo_seat(cell_id=cell_id),
                classic_command=(
                    f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
                ),
            )

            assert binding is not None
            [receipt] = provider_sessions.for_seat(cell_id, 1)
            assert receipt.content_hash == bound.content_hash
            assert receipt.model == model
            assert receipt.runtime == "claude-code"
            assert receipt.session_ref == "11111111-2222-4333-8444-555555555555"
            assert receipt.transport == "cmux_classic"
            assert receipt.required_skills == required_skills
            assert receipt.optional_skills == optional_skills
            assert receipt.software_revision == (
                "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
            )
            assert receipt.experiment_id == "ordinary"
            assert receipt.variant_id == "baseline"
            expected_package = materializer.for_seat(cell_id, 1)
            assert receipt.goal_sha256 == expected_package.goal_sha256
            assert receipt.instructions_sha256 == (
                expected_package.instructions_sha256
            )
            assert receipt.policy_hash == expected_package.policy_hash

    @pytest.mark.asyncio
    async def test_configured_cohort_resolver_is_used_over_the_ordinary_default(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nCohort instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            channel_launch=FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            ),
            channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
            cohort=lambda project_key: ("exp-42", "variant-b"),
            software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            session_acknowledger=_classic_acknowledger("11111111-2222-4333-8444-555555555555"),
        )

        await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        [receipt] = provider_sessions.for_seat("cell-demo", 1)
        assert receipt.experiment_id == "exp-42"
        assert receipt.variant_id == "variant-b"

    @pytest.mark.asyncio
    async def test_cohort_is_frozen_before_launch_not_re_resolved_at_the_ack(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        """INFRA-215 Slice A (hardened per independent review of
        d5d44af): the cohort must be resolved and frozen BEFORE the
        actual launch (``_activate_lead_seat``'s ``create_workspace``
        call) -- a live cohort change that happens strictly AFTER the
        launch but BEFORE the trust-confirmed receipt must never be
        stamped onto the receipt."""

        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nFrozen-cohort instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        live_cohort = ["exp-before-launch", "variant-before-launch"]
        port = FakePort(next_refs=[LEAD])
        # Mutate the live cohort source the INSTANT the actual launch
        # (workspace creation) fires -- simulating a concurrent
        # attribution change that happens strictly AFTER the launch but
        # BEFORE the trust confirmation/receipt that follows it.
        port.on_create = lambda title: live_cohort.__setitem__(
            slice(0, 2), ["exp-after-launch", "variant-after-launch"]
        )
        ensure = seater(
            bindings,
            port,
            channel_launch=FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            ),
            channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
            cohort=lambda project_key: (live_cohort[0], live_cohort[1]),
            software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            session_acknowledger=_classic_acknowledger("11111111-2222-4333-8444-555555555555"),
        )

        await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        [receipt] = provider_sessions.for_seat("cell-demo", 1)
        assert receipt.experiment_id == "exp-before-launch"
        assert receipt.variant_id == "variant-before-launch"

    @pytest.mark.asyncio
    async def test_legacy_unbound_seat_records_no_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path: Path,
    ) -> None:
        prompt = tmp_path / "prompts" / "claude-lead.md"
        prompt.parent.mkdir(parents=True, exist_ok=True)
        prompt.write_text("# claude-lead.md\n\nLegacy instructions.\n")
        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            prompt_files={"development": prompt},
            channel_launch=FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            ),
            channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
            launch_packages=lambda seat_id, generation: None,
            worker_generations=lambda seat_id: None,
            provider_sessions=provider_sessions,
        )

        await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert (
            database.scalar(
                "SELECT count(*) FROM events WHERE aggregate_type = "
                "'provider_session'"
            )
            == 0
        )

    @pytest.mark.asyncio
    async def test_no_receipt_when_no_live_proof_mechanism_is_configured(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        """A package is bound and the seat is created, but neither
        channel-trust nor an auth probe is wired -- pane/workspace
        creation alone is never a provider acknowledgement, so no
        receipt is recorded even though the seat itself succeeds."""

        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nUnproven instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
        )

        binding = await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert binding is not None
        assert provider_sessions.for_seat("cell-demo", 1) == []

    @pytest.mark.asyncio
    async def test_unconfirmed_trust_verdict_records_no_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        """A channel-launched seat whose trust confirmation never comes
        back confirmed is exactly the "requested but not acknowledged"
        case -- no receipt, even though the pane exists."""

        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nUnconfirmed instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            channel_launch=FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            ),
            channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=False)),
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
        )

        binding = await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert binding is not None
        assert provider_sessions.for_seat("cell-demo", 1) == []

    @pytest.mark.asyncio
    async def test_confirmed_trust_with_no_acknowledger_wired_records_no_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        """INFRA-215 Slice A (hardened per re-review of 858a92b): a
        confirmed channel-trust verdict proves the exact MCP/
        development-channel session registered -- it does NOT prove the
        underlying Claude model session was itself provider-
        acknowledged. With no ``session_acknowledger`` wired at all,
        this class has no way to obtain that proof, so no receipt is
        recorded even though trust is fully confirmed."""

        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nNo-acknowledger instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            channel_launch=FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            ),
            channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
            # No session_acknowledger.
        )

        binding = await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert binding is not None
        assert provider_sessions.for_seat("cell-demo", 1) == []

    @pytest.mark.asyncio
    async def test_confirmed_trust_with_absent_or_mismatched_ack_records_no_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        """Channel trust is confirmed, but the provider-session
        acknowledger reports no matching record (an absent OR
        mismatched provider session record are indistinguishable to
        this composer -- both surface as ``None``) -- no receipt."""

        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nMismatched-ack instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            channel_launch=FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            ),
            channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
            session_acknowledger=_classic_acknowledger(None),
        )

        binding = await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert binding is not None
        assert provider_sessions.for_seat("cell-demo", 1) == []

    @pytest.mark.asyncio
    async def test_a_failing_session_acknowledger_never_fails_the_seat(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        async def exploding_acknowledger(session_id: str) -> str | None:
            raise RuntimeError("boom")

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nExploding-ack instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            channel_launch=FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            ),
            channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
            session_acknowledger=exploding_acknowledger,
        )

        binding = await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert binding is not None
        assert provider_sessions.for_seat("cell-demo", 1) == []

    @pytest.mark.asyncio
    async def test_auth_probe_alone_never_proves_a_channel_less_launch(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        """INFRA-215 Slice A (hardening per independent review of
        d5d44af): a PRE-launch ``claude auth status`` probe pass proves
        account eligibility only -- never that the subsequently created
        pane actually started or acknowledged the requested session. A
        channel-less launch has no post-launch exact-session proof
        available at all, so no receipt is ever recorded for it, even
        though the auth probe passed and the seat itself succeeds."""

        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nAuth-probe instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            auth_probe=lambda profile_alias: True,
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
        )

        binding = await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert binding is not None
        assert provider_sessions.for_seat("cell-demo", 1) == []

    @pytest.mark.asyncio
    async def test_successful_auth_then_pane_launch_failure_yields_no_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        """Auth succeeds (eligibility proven), but the pane/session
        launch itself then fails -- no receipt, ever, for a launch that
        never completed."""

        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nLaunch-failure instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        port = FakePort(
            next_refs=[LEAD], fail={"create_workspace": CmuxUnavailable("denied")}
        )
        ensure = seater(
            bindings,
            port,
            auth_probe=lambda profile_alias: True,
            channel_launch=FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            ),
            channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
        )

        with pytest.raises(CmuxUnavailable):
            await ensure.ensure(
                **demo_seat(),
                classic_command=(
                    f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
                ),
            )

        assert provider_sessions.for_seat("cell-demo", 1) == []

    @pytest.mark.asyncio
    async def test_reseat_of_the_same_generation_is_idempotent_and_frozen(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nOriginal instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )
        generations: dict[str, int] = {"cell-demo": 1}

        class _DynamicChannelLaunch:
            """Each reseat below rotates to a DIFFERENT live session id
            -- the real launcher's channel config is always named after
            the EXACT session it was generated for, so this fake mirrors
            that instead of a single fixed path."""

            def generate(self, *, session_id: str, **kwargs: object) -> Path:
                return Path(f"/state/channels/{session_id}.mcp.json")

        port = FakePort(next_refs=[LEAD, FRESH, THIRD])
        ensure = seater(
            bindings,
            port,
            channel_launch=_DynamicChannelLaunch(),
            channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: generations.get(seat_id),
            provider_sessions=provider_sessions,
            software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            # The provider-observed reference is DERIVED from the
            # requested session UUID (first character swapped, keeping
            # it UUID-shaped) -- distinguishable across the several
            # distinct rotations this test drives.
            session_acknowledger=_classic_acknowledger_transform(
                lambda session_id: "f" + session_id[1:]
            ),
        )

        await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )
        [first_receipt] = provider_sessions.for_seat("cell-demo", 1)
        assert first_receipt.content_hash == bound.content_hash
        assert first_receipt.session_ref == "f" + SESSION[1:]

        # A reseat (session rotates at the cmux layer) of the SAME
        # bound generation still records the exact same immutable
        # package origin -- idempotent, keyed off the full launch
        # identity, so a DIFFERENT session_ref (the rotation) is a
        # genuinely new, distinguishable receipt for the SAME frozen
        # content_hash/software_revision.
        rotated_session = SESSION_2
        await ensure.ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=rotated_session,
            profile_alias="max-a",
            classic_command=(
                f"claude --session-id {rotated_session} {SKIP_PERMISSIONS_FLAG}"
            ),
        )
        receipts_for_gen_1 = provider_sessions.for_seat("cell-demo", 1)
        assert len(receipts_for_gen_1) == 2
        assert {r.session_ref for r in receipts_for_gen_1} == {
            "f" + SESSION[1:],
            "f" + rotated_session[1:],
        }
        assert {r.content_hash for r in receipts_for_gen_1} == {bound.content_hash}

        # Repeating the exact same rotated reseat again records nothing
        # new (true idempotency).
        await ensure.ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=rotated_session,
            profile_alias="max-a",
            classic_command=(
                f"claude --session-id {rotated_session} {SKIP_PERMISSIONS_FLAG}"
            ),
        )
        assert len(provider_sessions.for_seat("cell-demo", 1)) == 2

        # Binding a NEW generation and reseating with it current records
        # a receipt scoped to that new generation, distinct content_hash.
        (settings.repo_root / "prompts" / "claude-lead.md").write_text(
            "# claude-lead.md\n\nMutated after binding.\n", encoding="utf-8"
        )
        from hermes_orchestrator.config import load_settings

        mutated_settings = load_settings(settings.repo_root, settings.state_dir)
        mutated_binder = SeatPackageBinder(
            store, settings=mutated_settings, prompt_resolver=resolve_prompt_file
        )
        mutated_bound = mutated_binder.bind_seat("cell-demo", 2, "demo", "implementer")
        assert mutated_bound is not None
        assert mutated_bound.content_hash != bound.content_hash
        generations["cell-demo"] = 2

        second_rotation = "77777777-7777-4777-8777-aaaaaaaaaaaa"
        await ensure.ensure(
            project_key="demo",
            cell_id="cell-demo",
            session_id=second_rotation,
            profile_alias="max-a",
            classic_command=(
                f"claude --session-id {second_rotation} {SKIP_PERMISSIONS_FLAG}"
            ),
        )
        [gen_2_receipt] = provider_sessions.for_seat("cell-demo", 2)
        assert gen_2_receipt.content_hash == mutated_bound.content_hash
        assert gen_2_receipt.session_ref == "f" + second_rotation[1:]
        # Generation 1's receipts are untouched -- still exactly two.
        assert len(provider_sessions.for_seat("cell-demo", 1)) == 2

    @pytest.mark.asyncio
    async def test_reconciler_restart_recovery_records_a_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nRestart-recovery instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        bind_demo_lead(bindings)
        port = FakePort(next_refs=[FRESH])
        launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))
        trust = FakeTrustTrigger(verdict=TrustVerdict(confirmed=True))

        report = await reconciler(
            bindings,
            port,
            channel_launch=launch,
            channel_trust=trust,
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
            software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            session_acknowledger=_classic_acknowledger("11111111-2222-4333-8444-555555555555"),
        ).reconcile()

        assert report.replaced != ()
        [receipt] = provider_sessions.for_seat("cell-demo", 1)
        assert receipt.content_hash == bound.content_hash
        assert receipt.model == "fable"
        assert receipt.session_ref == "11111111-2222-4333-8444-555555555555"
        assert receipt.transport == "cmux_classic"
        assert receipt.software_revision == "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"

    @pytest.mark.asyncio
    async def test_reconciler_unconfirmed_trust_records_no_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nUnconfirmed restart.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        bind_demo_lead(bindings)
        port = FakePort(next_refs=[FRESH])
        launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))
        trust = FakeTrustTrigger(verdict=TrustVerdict(confirmed=False))

        await reconciler(
            bindings,
            port,
            channel_launch=launch,
            channel_trust=trust,
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
        ).reconcile()

        assert provider_sessions.for_seat("cell-demo", 1) == []

    @pytest.mark.asyncio
    async def test_reconciler_confirmed_trust_with_no_acknowledger_records_no_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        provider_sessions: ProviderSessionReceipts,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        """Restart recovery's confirmed channel-trust verdict proves
        channel registration only -- with no ``session_acknowledger``
        wired, this class has no way to obtain provider-observed proof,
        so no receipt is recorded even though trust is confirmed and
        the seat is successfully relaunched."""

        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nNo-acknowledger restart.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        bind_demo_lead(bindings)
        port = FakePort(next_refs=[FRESH])
        launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))
        trust = FakeTrustTrigger(verdict=TrustVerdict(confirmed=True))

        report = await reconciler(
            bindings,
            port,
            channel_launch=launch,
            channel_trust=trust,
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=provider_sessions,
            # No session_acknowledger.
        ).reconcile()

        assert report.replaced != ()
        assert provider_sessions.for_seat("cell-demo", 1) == []

    @pytest.mark.asyncio
    async def test_a_failing_provider_sessions_collaborator_never_fails_the_seat(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
        from hermes_orchestrator.role_packages import RolePackageStore
        from hermes_orchestrator.runtime import resolve_prompt_file
        from hermes_orchestrator.seat_packages import SeatPackageBinder

        class ExplodingProviderSessions:
            def record(self, **kwargs: object) -> None:
                raise RuntimeError("boom")

        settings = _variant_settings(
            tmp_path_factory,
            prompt_text="# claude-lead.md\n\nExploding-receipt instructions.\n",
            model="fable",
        )
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        bound = binder.bind_seat("cell-demo", 1, "demo", "implementer")
        assert bound is not None
        materializer = LaunchPackageMaterializer(
            store, root=settings.state_dir / "packages"
        )

        port = FakePort(next_refs=[LEAD])
        ensure = seater(
            bindings,
            port,
            channel_launch=FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            ),
            channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
            launch_packages=lambda seat_id, generation: materializer.for_seat(
                seat_id, generation
            ),
            worker_generations=lambda seat_id: 1,
            provider_sessions=ExplodingProviderSessions(),
        )

        binding = await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert binding is not None
        assert bindings.active_lead("cell-demo") is not None


class TestChannelLaunch:
    @pytest.mark.asyncio
    async def test_a_visible_lead_loads_its_role_contract(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        port = FakePort(next_refs=[LEAD])
        prompt = Path("/runtime/prompts/claude-lead.md")
        launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))

        await seater(
            bindings,
            port,
            prompt_files={"development": prompt},
            channel_launch=launch,
        ).ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        [created] = port.created
        assert created["command"] == (
            f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG} "
            f"--append-system-prompt-file {prompt} "
            f"--mcp-config /state/channels/{SESSION}.mcp.json "
            f"--dangerously-load-development-channels {CHANNEL_ENTRY}"
        )

    def test_the_extended_command_is_exact_and_grammar_bound(self) -> None:
        from hermes_orchestrator.cmux_surfaces import (
            classic_channel_command,
        )

        config = Path(f"/state/channels/{SESSION}.mcp.json")

        command = classic_channel_command(SESSION, resume=False, channel_config=config)

        assert command == (
            f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG} "
            f"--mcp-config {config} "
            f"--dangerously-load-development-channels {CHANNEL_ENTRY}"
        )

    def test_foreign_config_paths_are_refused(self) -> None:
        from hermes_orchestrator.cmux_surfaces import (
            classic_channel_command,
        )

        rogue = "88888888-8888-4888-8888-888888888888"
        for config in (
            Path(f"/state/evil dir/{SESSION}.mcp.json"),
            Path(f"/state/channels/{rogue}.mcp.json"),
            Path(f"state/channels/{SESSION}.mcp.json"),
            Path(f"/state/channels/{SESSION}.mcp.json;rm"),
            Path("/state/channels/settings.json"),
        ):
            with pytest.raises(CmuxBindingConflict):
                classic_channel_command(SESSION, resume=False, channel_config=config)

    @pytest.mark.asyncio
    async def test_a_new_seat_launches_with_its_generated_channel(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        port = FakePort(next_refs=[LEAD])
        launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))

        seat = await seater(bindings, port, channel_launch=launch).ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert seat is not None
        [created] = port.created
        assert created["command"] == (
            f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG} "
            f"--mcp-config /state/channels/{SESSION}.mcp.json "
            f"--dangerously-load-development-channels {CHANNEL_ENTRY}"
        )
        [generated] = launch.generated
        assert generated["session_id"] == SESSION
        assert generated["generation"] == 1
        assert bindings.is_classic(seat.binding_id, SESSION) is True
        # INFRA-207: the surface's native resume keeps the launched
        # channel extension (as ``--resume``), so a cmux-restored pane
        # does not silently drop the harness-control channel.
        assert port.resumes == [
            (
                LEAD,
                f"claude --resume {SESSION} {SKIP_PERMISSIONS_FLAG} "
                f"--mcp-config /state/channels/{SESSION}.mcp.json "
                f"--dangerously-load-development-channels {CHANNEL_ENTRY}",
            )
        ]

    @pytest.mark.asyncio
    async def test_the_channel_seat_carries_no_fakechat_material(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """Sol correction b4b545f3 (v5): the production classic-seat
        path adds no fakechat channel command and no fakechat port
        environment — hermes-control is the only channel extension."""

        port = FakePort(next_refs=[LEAD])
        launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))

        seat = await seater(bindings, port, channel_launch=launch).ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert seat is not None
        [created] = port.created
        assert "fakechat" not in str(created["command"])
        # INFRA-291 Slice B: the managed launch env always carries
        # CMUX_CLAUDE_HOOKS_DISABLED (no CMUX_CLAUDE_HOOK_CMUX_BIN here
        # since this seater is composed with neither `cmux_cli` nor an
        # `environ` carrying CMUX_BUNDLED_CLI_PATH).
        assert created["env"] == {
            "CLAUDE_CONFIG_DIR": "/profiles/max-a",
            "CMUX_CLAUDE_HOOKS_DISABLED": "1",
            "VITEST_BROWSER_TRACE": "off",
        }

    @pytest.mark.asyncio
    async def test_a_launcher_failure_falls_back_to_the_bare_command(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        port = FakePort(next_refs=[LEAD])
        launch = FakeChannelLaunch(error=FileNotFoundError("no build"))

        seat = await seater(bindings, port, channel_launch=launch).ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert seat is not None
        [created] = port.created
        assert created["command"] == (
            f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
        )

    @pytest.mark.asyncio
    async def test_a_launcher_failure_records_a_blocked_receipt(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """INFRA-195: a channel-less seat is never a silent fallback —
        one durable, actionable channel.blocked receipt says why."""

        from hermes_orchestrator.control_operations import (
            ControlOperations,
        )
        from hermes_orchestrator.events import EventStore

        port = FakePort(next_refs=[LEAD])
        launch = FakeChannelLaunch(error=FileNotFoundError("no build"))
        control = ControlOperations(database, events=EventStore(database))

        seat = await seater(
            bindings, port, channel_launch=launch, control=control
        ).ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert seat is not None
        [receipt] = control.pending_for_session(SESSION)
        assert receipt.kind == "channel.blocked"
        assert receipt.result["launcher_error"] == "no build"
        assert "Stop-hook" in str(receipt.reason)

    @pytest.mark.asyncio
    async def test_rotation_retires_the_old_sessions_channel_material(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        replacement = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        port = FakePort(next_refs=[LEAD, FRESH])
        launch = FakeChannelLaunch(config=Path(f"/state/channels/{SESSION}.mcp.json"))
        ensure = seater(bindings, port, channel_launch=launch)
        await ensure.ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )
        launch.config = Path(f"/state/channels/{replacement}.mcp.json")

        await ensure.ensure(
            **demo_seat(session_id=replacement),
            classic_command=(
                f"claude --session-id {replacement} {SKIP_PERMISSIONS_FLAG}"
            ),
        )

        # The rotated-away session's config and capability were
        # removed only after its workspace was confirmed closed.
        assert launch.cleaned == [SESSION]


# --------------------------------------------------------------------
# Channel-trust confirmation rides the managed-seat lifecycle
# (Sol correction f0a5a403, packet 4)
# --------------------------------------------------------------------

DIALOG_TEXT = (
    "Loading development channels\n"
    "  - server:hermes-control\n"
    "  [x] I am using this for local development\n"
    "  Press Enter to confirm, Esc to cancel"
)

CHANNEL_ARGV = [
    "claude",
    "--session-id",
    SESSION,
    SKIP_PERMISSIONS_FLAG,
    "--mcp-config",
    f"/state/channels/{SESSION}.mcp.json",
    "--dangerously-load-development-channels",
    "server:hermes-control",
]


def trust_package(tmp_path: Path) -> Path:
    """A sidecar package laid out exactly as production resolves it:
    ``<root>/dist/src/main.js`` with the manifest at ``<root>`` — so
    ``entry.parents[2]`` is the package root, as in the real
    ``channels/hermes-control`` layout."""

    root = tmp_path / "artifact" / "channels" / "hermes-control"
    (root / "dist" / "src").mkdir(parents=True)
    (root / "package.json").write_text(
        json.dumps({"name": "hermes-control-channel", "version": "9.9.9"}),
        encoding="utf-8",
    )
    entry = root / "dist" / "src" / "main.js"
    entry.write_text("console.log('hermes-control');\n", encoding="utf-8")
    return entry


def capture_trust_anchor(
    database: Database,
    entry: Path,
    *,
    surface_uuid: str = LEAD.surface_uuid,
    prompt_pattern: str = APPROVED_PROMPT_PATTERN,
) -> object:
    events = EventStore(database)
    return ChannelTrustAnchors(database, events=events).capture(
        cell_id="cell-demo",
        profile_alias="max-a",
        entry_path=entry,
        package_root=entry.parents[2],
        channel_entry="server:hermes-control",
        launch_argv_template=CHANNEL_ARGV,
        workspace_uuid=LEAD.workspace_uuid,
        surface_uuid=surface_uuid,
        session_id=SESSION,
        prompt_pattern=prompt_pattern,
    )


async def _no_sleep(_seconds: float) -> None:
    return None


def trust_confirmer(
    database: Database,
    port: FakePort,
    entry: Path,
    *,
    control: ControlOperations,
    wait_seconds: int = 90,
    argv: list[str] | None = None,
) -> ChannelTrustConfirmer:
    ticks = iter(float(tick) for tick in range(10_000))
    live = list(CHANNEL_ARGV) if argv is None else list(argv)
    return ChannelTrustConfirmer(
        database=database,
        events=EventStore(database),
        control=control,
        port=port,
        entry_resolver=lambda: entry,
        live_argv=lambda _session: list(live),
        wait_seconds=wait_seconds,
        clock=lambda: next(ticks),
        sleep=_no_sleep,
    )


def control_operation_kinds(database: Database) -> list[str]:
    rows = database.execute(
        "SELECT kind FROM control_operations ORDER BY rowid ASC"
    ).fetchall()
    return [str(row["kind"]) for row in rows]


class FakeTrustTrigger:
    def __init__(
        self,
        error: Exception | None = None,
        verdict: TrustVerdict | None = None,
    ) -> None:
        self.calls: list[object] = []
        self.error = error
        self.verdict = verdict

    async def confirm_seat(self, binding: object) -> object | None:
        self.calls.append(binding)
        if self.error is not None:
            raise self.error
        return self.verdict


def _classic_acknowledger(
    reference: str | None,
) -> Callable[[str], object]:
    """A fake ``session_acknowledger`` for classic (cmux) seats: returns
    ``reference`` (the provider-observed session ref) regardless of the
    requested session UUID, or ``None`` to model "no acknowledgement
    exists"."""

    async def acknowledge(session_id: str) -> str | None:
        return reference

    return acknowledge


def _classic_acknowledger_transform(
    transform: Callable[[str], str | None],
) -> Callable[[str], object]:
    """A fake ``session_acknowledger`` whose provider-observed reference
    is DERIVED from the requested session UUID -- for tests exercising
    several distinct sessions that must still map to distinguishable
    acknowledged references."""

    async def acknowledge(session_id: str) -> str | None:
        return transform(session_id)

    return acknowledge


@dataclass
class SequencedScreenPort(FakePort):
    """A FakePort whose ``read_screen`` serves a scripted sequence:
    entries are consumed in order (the last one repeats), and an
    exception entry raises instead of returning — so the pane can
    change, or the surface vanish, between the watcher's detection
    read and the gate's last-moment re-read."""

    screen_sequence: list[object] = field(default_factory=list)

    async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
        self.screen_reads += 1
        step = (
            self.screen_sequence.pop(0)
            if len(self.screen_sequence) > 1
            else self.screen_sequence[0]
        )
        if isinstance(step, Exception):
            raise step
        return str(step)


class TestChannelTrustLifecycle:
    """The bounded watcher and trust gate run automatically for the
    exact newly created channel-launched binding — the manually invoked
    channel-trust-confirm CLI command is no longer the only path."""

    @pytest.mark.asyncio
    async def test_a_trusted_seat_auto_confirms_one_enter_without_the_cli(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        seed_cell(database)
        entry = trust_package(tmp_path)
        capture_trust_anchor(database, entry)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(next_refs=[LEAD], screen=f"...\n{DIALOG_TEXT}\n")
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )
        confirmer = trust_confirmer(database, port, entry, control=control)

        seat = await seater(
            bindings,
            port,
            channel_launch=launch,
            control=control,
            channel_trust=confirmer,
        ).ensure(
            **demo_seat(),
            classic_command=(
                f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
            ),
        )

        assert seat is not None
        # Exactly one Enter, sent to the exact bound surface, with no
        # manual channel-trust-confirm invocation anywhere.
        assert port.confirmed == [LEAD]
        assert control_operation_kinds(database) == [
            "channel.confirm_claimed",
            "channel.auto_confirmed",
        ]
        # The watch detection read plus the gate's last-moment live
        # re-read of the exact surface immediately before the Enter
        # (Sol correction a9cc6d5f packet 3).
        assert port.screen_reads >= 2

    @pytest.mark.asyncio
    async def test_repeated_and_concurrent_triggers_send_at_most_one_enter(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        seed_cell(database)
        entry = trust_package(tmp_path)
        capture_trust_anchor(database, entry)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(next_refs=[LEAD], screen=f"...\n{DIALOG_TEXT}\n")
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )
        confirmer = trust_confirmer(database, port, entry, control=control)
        await seater(
            bindings,
            port,
            channel_launch=launch,
            control=control,
            channel_trust=confirmer,
        ).ensure(
            **demo_seat(),
            classic_command=(
                f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
            ),
        )
        binding = bindings.active_lead("cell-demo")
        assert binding is not None

        first, second = await asyncio.gather(
            confirmer.confirm_seat(binding),
            confirmer.confirm_seat(binding),
        )

        # The lifecycle trigger already pressed the one Enter; the
        # durable claim CAS refuses every later or concurrent trigger
        # for the same launch.
        assert port.confirmed == [LEAD]
        for verdict in (first, second):
            assert verdict is not None
            assert verdict.confirmed is False
            assert verdict.first_failure == "confirm_already_claimed"

    @pytest.mark.asyncio
    async def test_prompt_mismatch_sends_zero_keys(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        seed_cell(database)
        entry = trust_package(tmp_path)
        capture_trust_anchor(database, entry)
        control = ControlOperations(database, events=EventStore(database))
        # The watcher sees a dialog-shaped screen, but the full approved
        # four-marker sequence is not on it.
        port = FakePort(
            screen=(
                "Loading development channels\n"
                "  - server:hermes-control\n"
                "  Press Y to do something unexpected"
            )
        )
        binding = bind_demo_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == []
        assert verdict is not None
        assert verdict.confirmed is False
        assert verdict.first_failure == "prompt_match"
        assert control_operation_kinds(database) == [
            "channel.approval_required"
        ]

    @pytest.mark.asyncio
    async def test_surface_drift_with_matching_content_rebinds_and_confirms(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """INFRA-208: before the rebind trigger existed, an anchor bound
        to a different surface than the live seat could only refuse —
        this is exactly the shape a managed rotation leaves behind. The
        content re-measured at the (unchanged) entry path is
        byte-identical to what the anchor already proved, so
        ``confirm_seat`` now carries the anchor forward to the live
        surface itself, and the gate then matches fully and presses the
        one Enter — zero manual dialog clicks."""

        seed_cell(database)
        entry = trust_package(tmp_path)
        # The anchor was trusted for a different surface than the one
        # this seat is bound to — the live identity a rotation leaves.
        predecessor = capture_trust_anchor(
            database, entry, surface_uuid=THIRD.surface_uuid
        )
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bind_demo_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == [LEAD]
        assert verdict is not None
        assert verdict.confirmed is True
        assert control_operation_kinds(database) == [
            "channel.confirm_claimed",
            "channel.auto_confirmed",
        ]
        successor = ChannelTrustAnchors(
            database, events=EventStore(database)
        ).active_for_cell("cell-demo")
        assert successor is not None
        assert successor.anchor_id != predecessor.anchor_id
        assert successor.surface_uuid == LEAD.surface_uuid
        assert successor.prompt_pattern == predecessor.prompt_pattern

    @pytest.mark.asyncio
    async def test_a_rebind_refusal_records_a_receipt_and_still_reaches_approval(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """A rebind attempt can itself refuse — here, the build at the
        live entry path changed after the anchor was trusted, so the
        content re-measured no longer matches: a genuinely new trust
        decision, not a rotation. That refusal is recorded durably as
        ``channel.rebind_refused``, and the seat still falls through to
        the gate's own existing approval-required path exactly as it
        did before INFRA-208 — the dialog path and its receipts are
        unchanged."""

        seed_cell(database)
        entry = trust_package(tmp_path)
        capture_trust_anchor(database, entry, surface_uuid=THIRD.surface_uuid)
        # The build at this same path changed after the anchor was
        # trusted.
        entry.write_text("console.log('a different build');\n", encoding="utf-8")
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bind_demo_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == []
        assert verdict is not None
        assert verdict.confirmed is False
        assert control_operation_kinds(database) == [
            "channel.rebind_refused",
            "channel.approval_required",
        ]
        row = database.execute(
            "SELECT reason, result_json FROM control_operations "
            "WHERE kind = 'channel.rebind_refused'"
        ).fetchone()
        assert row is not None
        assert "REBIND REFUSED" in str(row["reason"])
        assert "error" in json.loads(str(row["result_json"]))
        # The predecessor anchor is untouched by the refused rebind —
        # the gate below evaluates against it directly.
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        anchor = anchors.active_for_cell("cell-demo")
        assert anchor is not None
        assert anchor.surface_uuid == THIRD.surface_uuid

    @pytest.mark.asyncio
    async def test_session_rotation_with_unchanged_content_rebinds_with_no_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """INFRA-263: a managed rotation's replacement seat, seated on a
        genuinely NEW session, whose sidecar artifact is byte-identical
        to what the retired session's anchor already proved — the
        rebind trigger carries the anchor forward automatically, the
        gate presses the one Enter, and zero approval-required receipts
        are ever recorded: the retired session's anchor is retired only
        inside the SAME rebind that proves and inserts the exact
        replacement anchor (requirement 3)."""

        seed_cell(database)
        entry = trust_package(tmp_path)
        predecessor = capture_trust_anchor(database, entry)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION_2,
            profile_alias="max-a",
            ref=LEAD,
        )
        rotated_argv = [token.replace(SESSION, SESSION_2) for token in CHANNEL_ARGV]
        confirmer = trust_confirmer(
            database, port, entry, control=control, argv=rotated_argv
        )

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == [LEAD]
        assert verdict is not None
        assert verdict.confirmed is True
        assert control_operation_kinds(database) == [
            "channel.confirm_claimed",
            "channel.auto_confirmed",
        ]
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        successor = anchors.active_for_cell("cell-demo")
        assert successor is not None
        assert successor.anchor_id != predecessor.anchor_id
        assert successor.session_id == SESSION_2
        assert successor.workspace_uuid == LEAD.workspace_uuid
        assert successor.surface_uuid == LEAD.surface_uuid
        assert successor.prompt_pattern == predecessor.prompt_pattern
        assert anchors.get(predecessor.anchor_id).state == "retired"

    @pytest.mark.asyncio
    async def test_session_rotation_with_content_drift_refuses_with_stale_anchor_evidence(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """INFRA-263's live trigger: a managed rotation's replacement
        session's sidecar artifact content genuinely differs from what
        the RETIRED session's still-active anchor proved. ``rebind``
        correctly refuses (real drift), and the fall-through gate
        evaluation refuses too — but its ``channel.approval_required``
        receipt now carries ``stale_anchor_id`` and the full evidence
        (entry/package paths, argv, screen, digests), so the operator's
        visible confirmation can later be turned into the replacement's
        own proven anchor."""

        seed_cell(database)
        entry = trust_package(tmp_path)
        predecessor = capture_trust_anchor(database, entry)
        # A genuinely different build at the SAME canonical path — the
        # replacement session's rebuilt sidecar artifact.
        entry.write_text(
            "console.log('a rotated, rebuilt binary');\n", encoding="utf-8"
        )
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION_2,
            profile_alias="max-a",
            ref=LEAD,
        )
        rotated_argv = [token.replace(SESSION, SESSION_2) for token in CHANNEL_ARGV]
        confirmer = trust_confirmer(
            database, port, entry, control=control, argv=rotated_argv
        )

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == []
        assert verdict is not None
        assert verdict.confirmed is False
        assert control_operation_kinds(database) == [
            "channel.rebind_refused",
            "channel.approval_required",
        ]
        row = database.execute(
            "SELECT result_json FROM control_operations "
            "WHERE kind = 'channel.approval_required'"
        ).fetchone()
        assert row is not None
        result = json.loads(str(row["result_json"]))
        assert result["stale_anchor_id"] == predecessor.anchor_id
        assert result["session_id"] == SESSION_2
        assert result["entry_path"] == str(entry)
        assert result["package_root"] == str(entry.parents[2])
        assert result["launch_argv"] == rotated_argv
        assert result["screen"] == f"...\n{DIALOG_TEXT}\n"
        assert result["entry_sha256"] is not None
        assert result["dist_tree_sha256"] is not None
        # The predecessor (retired session's) anchor is untouched by
        # the refusal — it still names the retired session.
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        anchor = anchors.active_for_cell("cell-demo")
        assert anchor is not None
        assert anchor.anchor_id == predecessor.anchor_id
        assert anchor.session_id == SESSION

    @pytest.mark.asyncio
    async def test_an_anchorless_cell_adopts_the_projects_proven_anchor(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """INFRA-198 blocker 1 (observed live 2026-09-01): ``start-lane``
        created visible harness cell 8369559d with NO anchor of its own,
        while every existing anchor belonged to the development cell of
        the same project. Trust was cell-scoped, so ``anchor_present``
        refused on every attempt and no retry could ever succeed --
        ``capture`` records a MANUAL trust event, so the new cell had no
        path to acquire one.

        The operator's proof is a PROGRAM identity, not a property of a
        cell, so the sibling's proven anchor is carried onto this cell
        before the gate runs and the seat auto-confirms with zero manual
        dialog clicks. This drives the real ``confirm_seat`` path: it is
        the assertion that the production caller exists at all."""

        seed_cell(database)
        seed_harness_cell(database)
        entry = trust_package(tmp_path)
        # The one proven anchor belongs to the DEVELOPMENT cell.
        source = capture_trust_anchor(database, entry)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bind_harness_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert verdict is not None
        assert verdict.confirmed is True
        assert port.confirmed == [HARNESS]
        assert control_operation_kinds(database) == [
            "channel.confirm_claimed",
            "channel.auto_confirmed",
        ]
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        adopted = anchors.active_for_cell("cell-harness")
        assert adopted is not None
        assert adopted.anchor_id != source.anchor_id
        assert adopted.prompt_pattern == source.prompt_pattern
        # Adoption COPIES: the development cell keeps its own trust.
        kept = anchors.active_for_cell("cell-demo")
        assert kept is not None
        assert kept.anchor_id == source.anchor_id

    @pytest.mark.asyncio
    async def test_anchorless_cell_skips_an_incompatible_legacy_anchor(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """A stale same-project proof must not mask a compatible proof.

        The live rotation had an old same-project anchor whose argv was
        captured before launch-argument normalization.  A current anchor
        for the identical build existed on another project, but selecting
        only the first source left the replacement at the manual prompt.
        """

        seed_cell(database)
        seed_harness_cell(database)
        seed_new_project_cell(database)
        entry = trust_package(tmp_path)
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        anchors.capture(
            cell_id="cell-demo",
            profile_alias="max-a",
            entry_path=entry,
            package_root=entry.parents[2],
            channel_entry="server:hermes-control",
            launch_argv_template=[*CHANNEL_ARGV, "--legacy-extra-flag"],
            workspace_uuid=LEAD.workspace_uuid,
            surface_uuid=LEAD.surface_uuid,
            session_id=SESSION,
            prompt_pattern=APPROVED_PROMPT_PATTERN,
        )
        source_argv = [
            "claude",
            "--session-id",
            NEW_PROJECT_SESSION,
            SKIP_PERMISSIONS_FLAG,
            "--mcp-config",
            f"/state/channels/{NEW_PROJECT_SESSION}.mcp.json",
            "--dangerously-load-development-channels",
            "server:hermes-control",
        ]
        current = anchors.capture(
            cell_id="cell-newproj",
            profile_alias="max-a",
            entry_path=entry,
            package_root=entry.parents[2],
            channel_entry="server:hermes-control",
            launch_argv_template=source_argv,
            workspace_uuid=NEWPROJ.workspace_uuid,
            surface_uuid=NEWPROJ.surface_uuid,
            session_id=NEW_PROJECT_SESSION,
            prompt_pattern=APPROVED_PROMPT_PATTERN,
        )
        live_argv = [
            "claude",
            "--session-id",
            HARNESS_SESSION,
            SKIP_PERMISSIONS_FLAG,
            "--mcp-config",
            f"/state/channels/{HARNESS_SESSION}.mcp.json",
            "--dangerously-load-development-channels",
            "server:hermes-control",
        ]
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bind_harness_lead(bindings)
        confirmer = trust_confirmer(
            database, port, entry, control=control, argv=live_argv
        )

        verdict = await confirmer.confirm_seat(binding)

        assert verdict is not None
        assert verdict.confirmed is True
        assert port.confirmed == [HARNESS]
        adopted = anchors.active_for_cell("cell-harness")
        assert adopted is not None
        assert adopted.launch_argv_template == current.launch_argv_template
        assert control_operation_kinds(database) == [
            "channel.confirm_claimed",
            "channel.auto_confirmed",
        ]

    @pytest.mark.asyncio
    async def test_an_adopt_refusal_records_a_receipt_and_still_reaches_approval(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """An adoption can itself refuse -- here the build at the live
        entry path changed after the sibling's anchor was trusted, so
        the content re-measured no longer matches: a genuinely new trust
        decision. It is recorded as ``channel.adopt_refused`` and the
        seat still falls through to the gate's existing
        approval-required path, leaving the manual dialog and its
        receipts exactly as they were."""

        seed_cell(database)
        seed_harness_cell(database)
        entry = trust_package(tmp_path)
        source = capture_trust_anchor(database, entry)
        entry.write_text("console.log('a different build');\n", encoding="utf-8")
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bind_harness_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == []
        assert verdict is not None
        assert verdict.confirmed is False
        assert control_operation_kinds(database) == [
            "channel.adopt_refused",
            "channel.approval_required",
        ]
        row = database.execute(
            "SELECT reason, result_json FROM control_operations "
            "WHERE kind = 'channel.adopt_refused'"
        ).fetchone()
        assert row is not None
        assert "ADOPT REFUSED" in str(row["reason"])
        # Nothing was minted for the anchorless cell.
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        assert anchors.active_for_cell("cell-harness") is None
        assert anchors.active_for_cell("cell-demo").anchor_id == source.anchor_id

    @pytest.mark.asyncio
    async def test_adopt_refused_receipt_lists_every_attempted_source_cell(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """Every candidate ``proven_source_cells`` names is genuinely
        tried in order -- the receipt must therefore account for each
        one, not just the first. Both the same-project and the
        cross-project candidate here carry a stale (legacy shell-split)
        launch argv template, so both refuse, and the single
        ``channel.adopt_refused`` receipt must list both attempted
        cells, same project first."""

        seed_cell(database)
        seed_harness_cell(database)
        seed_new_project_cell(database)
        entry = trust_package(tmp_path)
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        demo_source = anchors.capture(
            cell_id="cell-demo",
            profile_alias="max-a",
            entry_path=entry,
            package_root=entry.parents[2],
            channel_entry="server:hermes-control",
            launch_argv_template=[*CHANNEL_ARGV, "--legacy-extra-flag"],
            workspace_uuid=LEAD.workspace_uuid,
            surface_uuid=LEAD.surface_uuid,
            session_id=SESSION,
            prompt_pattern=APPROVED_PROMPT_PATTERN,
        )
        newproj_source_argv = [
            "claude",
            "--session-id",
            NEW_PROJECT_SESSION,
            SKIP_PERMISSIONS_FLAG,
            "--mcp-config",
            f"/state/channels/{NEW_PROJECT_SESSION}.mcp.json",
            "--dangerously-load-development-channels",
            "server:hermes-control",
            "--legacy-extra-flag",
        ]
        newproj_source = anchors.capture(
            cell_id="cell-newproj",
            profile_alias="max-a",
            entry_path=entry,
            package_root=entry.parents[2],
            channel_entry="server:hermes-control",
            launch_argv_template=newproj_source_argv,
            workspace_uuid=NEWPROJ.workspace_uuid,
            surface_uuid=NEWPROJ.surface_uuid,
            session_id=NEW_PROJECT_SESSION,
            prompt_pattern=APPROVED_PROMPT_PATTERN,
        )
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bind_harness_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == []
        assert verdict is not None
        assert verdict.confirmed is False
        assert control_operation_kinds(database) == [
            "channel.adopt_refused",
            "channel.approval_required",
        ]
        rows = database.execute(
            "SELECT reason, result_json FROM control_operations "
            "WHERE kind = 'channel.adopt_refused'"
        ).fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert "ADOPT REFUSED" in str(row["reason"])
        result = json.loads(str(row["result_json"]))
        assert result["source_cell_ids"] == ["cell-demo", "cell-newproj"]
        # Nothing was minted for the anchorless cell, and both attempted
        # candidates' anchors are untouched.
        assert anchors.active_for_cell("cell-harness") is None
        assert (
            anchors.active_for_cell("cell-demo").anchor_id
            == demo_source.anchor_id
        )
        assert (
            anchors.active_for_cell("cell-newproj").anchor_id
            == newproj_source.anchor_id
        )

    @pytest.mark.asyncio
    async def test_a_new_project_cell_adopts_another_projects_proven_anchor(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """INFRA-187 reopened (observed live 2026-09-02): the first
        Fable cell of a brand-new project (``harness-lab``) launched on
        the SAME unchanged hermes-control build as every proven cell of
        an existing project (``demo``), yet ``anchor_present`` refused
        because ``proven_source_cell`` only ever considered siblings of
        the SAME project -- and a brand-new project has none, ever.

        With no same-project sibling, the new project's cell now adopts
        the OTHER project's proven anchor before the gate runs, and
        ``evaluate`` passes ``anchor_present`` and auto-confirms with
        zero manual dialog clicks -- exactly the same wiring the
        same-project adoption test exercises, just across a project
        boundary."""

        seed_cell(database)
        seed_new_project_cell(database)
        entry = trust_package(tmp_path)
        # The one proven anchor belongs to project "demo"'s cell.
        source = capture_trust_anchor(database, entry)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bind_new_project_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert verdict is not None
        assert verdict.confirmed is True
        assert port.confirmed == [NEWPROJ]
        assert control_operation_kinds(database) == [
            "channel.confirm_claimed",
            "channel.auto_confirmed",
        ]
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        adopted = anchors.active_for_cell("cell-newproj")
        assert adopted is not None
        assert adopted.anchor_id != source.anchor_id
        assert adopted.prompt_pattern == source.prompt_pattern
        # Adoption COPIES across the project boundary: the source
        # project's cell keeps its own trust untouched.
        kept = anchors.active_for_cell("cell-demo")
        assert kept is not None
        assert kept.anchor_id == source.anchor_id
        payload = json.loads(
            str(
                database.execute(
                    "SELECT payload_json FROM events "
                    "WHERE aggregate_type = 'channel_trust_anchor' "
                    "AND aggregate_id = ?",
                    (adopted.anchor_id,),
                ).fetchone()["payload_json"]
            )
        )
        assert payload["source_cell_id"] == "cell-demo"
        assert payload["source_project_key"] == "demo"

    @pytest.mark.asyncio
    async def test_replacement_cell_adopts_trust_after_source_cell_dies(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """A manual trust decision proves the unchanged channel build,
        not the lifetime of the cell that happened to display it."""

        seed_cell(database)
        seed_new_project_cell(database)
        entry = trust_package(tmp_path)
        source = capture_trust_anchor(database, entry)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET state = 'failed' WHERE cell_id = ?",
                ("cell-demo",),
            )
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bind_new_project_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert verdict is not None
        assert verdict.confirmed is True
        assert port.confirmed == [NEWPROJ]
        adopted = ChannelTrustAnchors(
            database, events=EventStore(database)
        ).active_for_cell("cell-newproj")
        assert adopted is not None
        assert adopted.anchor_id != source.anchor_id

    @pytest.mark.asyncio
    async def test_a_same_session_and_surface_re_ensure_never_rebinds(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """No rotation happened — the active anchor already binds this
        exact session and surface — so ``confirm_seat`` never attempts
        a rebind at all: no predecessor is retired, no successor is
        minted, and the single anchor captured for this seat is the
        exact one the gate matches against."""

        seed_cell(database)
        entry = trust_package(tmp_path)
        original = capture_trust_anchor(database, entry)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bind_demo_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert verdict is not None
        assert verdict.confirmed is True
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        active = anchors.active_for_cell("cell-demo")
        assert active is not None
        assert active.anchor_id == original.anchor_id
        rows = database.execute(
            "SELECT event_type FROM events "
            "WHERE event_type LIKE 'channel_trust_anchor.%' ORDER BY sequence"
        ).fetchall()
        assert [str(row["event_type"]) for row in rows] == [
            "channel_trust_anchor.captured"
        ]
        assert "channel.rebind_refused" not in control_operation_kinds(database)

    @pytest.mark.asyncio
    async def test_managed_rotation_to_the_selected_profile_rebinds_and_confirms(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """Sol correction 531484d2: the realistic managed account
        rotation. Trust was proven on profile max-a (session SESSION,
        surface THIRD). Hermes selects a different healthy profile
        max-b and seats the replacement exactly as production does —
        write-ahead intent naming (SESSION_2, max-b), bound to the new
        workspace as a residual row, promoted to the cell's active lead
        binding — and the replacement launches with the same shared
        command shape, differing only at the session slots. The seat
        trigger carries the anchor forward to max-b/SESSION_2/LEAD and
        the gate presses the one Enter: zero manual dialog clicks."""

        seed_cell(database)
        entry = trust_package(tmp_path)
        predecessor = capture_trust_anchor(
            database, entry, surface_uuid=THIRD.surface_uuid
        )
        intent = bindings.record_intent(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION_2,
            profile_alias="max-b",
        )
        residual = bindings.bind_intent(intent.intent_id, ref=LEAD)
        binding = bindings.activate_residual(residual.binding_id)
        rotated_argv = [token.replace(SESSION, SESSION_2) for token in CHANNEL_ARGV]
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        confirmer = trust_confirmer(
            database, port, entry, control=control, argv=rotated_argv
        )

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == [LEAD]
        assert verdict is not None
        assert verdict.confirmed is True
        assert control_operation_kinds(database) == [
            "channel.confirm_claimed",
            "channel.auto_confirmed",
        ]
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        successor = anchors.active_for_cell("cell-demo")
        assert successor is not None
        assert successor.anchor_id != predecessor.anchor_id
        assert successor.profile_alias == "max-b"
        assert successor.session_id == SESSION_2
        assert successor.surface_uuid == LEAD.surface_uuid
        assert successor.workspace_uuid == LEAD.workspace_uuid
        # Content, prompt evidence, and the trusted launch template are
        # the predecessor's — only the seat identity moved.
        assert successor.prompt_pattern == predecessor.prompt_pattern
        assert successor.launch_argv_template == tuple(CHANNEL_ARGV)
        assert anchors.get(predecessor.anchor_id).state == "retired"
        rebound = database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'channel_trust_anchor.rebound'"
        ).fetchone()
        payload = json.loads(str(rebound["payload_json"]))
        assert payload["predecessor_anchor_id"] == predecessor.anchor_id
        assert payload["predecessor_profile_alias"] == "max-a"
        assert payload["selected_binding_id"] == binding.binding_id
        assert payload["selected_intent_id"] == intent.intent_id

    @pytest.mark.asyncio
    async def test_anchorless_cell_adopts_cross_project_trust_onto_the_selected_profile(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """Live evidence (2026-09-03 05:30:45Z, cell 83b52ed1, project
        agent-orchestration): the same-project candidate was an anchor
        on a FAILED cell whose ``launch_argv_template`` was captured
        before argv normalization -- shell-split and unable to ever
        match -- so ``adopt`` refused it on argv shape. The next
        candidate, tried automatically because no source is special-
        cased, was an active anchor of ANOTHER project on a compatible
        template, profile max-a. The seat being confirmed was durably
        seated on a DIFFERENT profile, max-b, via Hermes's own
        write-ahead intent path. Adoption must skip the stale
        same-project anchor, cross the project boundary for the
        compatible one, and still honor the seat's durably selected
        profile -- all in a single automatic pass with no manual dialog
        click."""

        seed_cell(database, state="failed")
        seed_harness_cell(database)
        seed_new_project_cell(database)
        entry = trust_package(tmp_path)
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        # Same-project candidate: a proven anchor on a FAILED cell whose
        # argv was captured before normalization -- can never match.
        anchors.capture(
            cell_id="cell-demo",
            profile_alias="max-a",
            entry_path=entry,
            package_root=entry.parents[2],
            channel_entry="server:hermes-control",
            launch_argv_template=[*CHANNEL_ARGV, "--legacy-extra-flag"],
            workspace_uuid=LEAD.workspace_uuid,
            surface_uuid=LEAD.surface_uuid,
            session_id=SESSION,
            prompt_pattern=APPROVED_PROMPT_PATTERN,
        )
        # Cross-project candidate: an active cell of another project
        # with a compatible template on the predecessor's profile.
        source_argv = [
            "claude",
            "--session-id",
            NEW_PROJECT_SESSION,
            SKIP_PERMISSIONS_FLAG,
            "--mcp-config",
            f"/state/channels/{NEW_PROJECT_SESSION}.mcp.json",
            "--dangerously-load-development-channels",
            "server:hermes-control",
        ]
        source = anchors.capture(
            cell_id="cell-newproj",
            profile_alias="max-a",
            entry_path=entry,
            package_root=entry.parents[2],
            channel_entry="server:hermes-control",
            launch_argv_template=source_argv,
            workspace_uuid=NEWPROJ.workspace_uuid,
            surface_uuid=NEWPROJ.surface_uuid,
            session_id=NEW_PROJECT_SESSION,
            prompt_pattern=APPROVED_PROMPT_PATTERN,
        )
        # The seat under confirmation: an anchorless cell of the first
        # project, durably seated on profile max-b exactly as
        # production seats a Hermes-selected replacement.
        intent = bindings.record_intent(
            project_key="demo",
            cell_id="cell-harness",
            session_id=HARNESS_SESSION,
            profile_alias="max-b",
        )
        residual = bindings.bind_intent(intent.intent_id, ref=HARNESS)
        binding = bindings.activate_residual(residual.binding_id)
        live_argv = [
            "claude",
            "--session-id",
            HARNESS_SESSION,
            SKIP_PERMISSIONS_FLAG,
            "--mcp-config",
            f"/state/channels/{HARNESS_SESSION}.mcp.json",
            "--dangerously-load-development-channels",
            "server:hermes-control",
        ]
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        confirmer = trust_confirmer(
            database, port, entry, control=control, argv=live_argv
        )

        verdict = await confirmer.confirm_seat(binding)

        assert verdict is not None
        assert verdict.confirmed is True
        assert port.confirmed == [HARNESS]
        assert control_operation_kinds(database) == [
            "channel.confirm_claimed",
            "channel.auto_confirmed",
        ]
        adopted = anchors.active_for_cell("cell-harness")
        assert adopted is not None
        assert adopted.profile_alias == "max-b"
        assert adopted.launch_argv_template == source.launch_argv_template
        # Both attempted candidates' own anchors are untouched.
        stale = anchors.active_for_cell("cell-demo")
        assert stale is not None
        still_source = anchors.active_for_cell("cell-newproj")
        assert still_source is not None
        assert still_source.anchor_id == source.anchor_id
        payload = json.loads(
            str(
                database.execute(
                    "SELECT payload_json FROM events "
                    "WHERE aggregate_type = 'channel_trust_anchor' "
                    "AND aggregate_id = ?",
                    (adopted.anchor_id,),
                ).fetchone()["payload_json"]
            )
        )
        assert payload["predecessor_profile_alias"] == "max-a"
        assert payload["selected_binding_id"] == binding.binding_id
        assert payload["selected_intent_id"] == intent.intent_id
        assert payload["source_cell_id"] == "cell-newproj"
        assert payload["source_project_key"] == "harness-lab"

    @pytest.mark.asyncio
    async def test_a_profile_no_durable_selection_names_sends_zero_keys(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """The seat claims a different profile than the anchor's, but
        it was minted outside Hermes's write-ahead intent path — there
        is no durable selection proving max-b was chosen for this
        session. The rebind refuses (recorded as
        ``channel.rebind_refused``), the anchor is untouched, and the
        gate's own approval-required path follows with zero keys."""

        seed_cell(database)
        entry = trust_package(tmp_path)
        predecessor = capture_trust_anchor(
            database, entry, surface_uuid=THIRD.surface_uuid
        )
        binding = bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION_2,
            profile_alias="max-b",
            ref=LEAD,
        )
        rotated_argv = [token.replace(SESSION, SESSION_2) for token in CHANNEL_ARGV]
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        confirmer = trust_confirmer(
            database, port, entry, control=control, argv=rotated_argv
        )

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == []
        assert verdict is not None
        assert verdict.confirmed is False
        assert control_operation_kinds(database) == [
            "channel.rebind_refused",
            "channel.approval_required",
        ]
        row = database.execute(
            "SELECT result_json FROM control_operations "
            "WHERE kind = 'channel.rebind_refused'"
        ).fetchone()
        assert "Harness-selected replacement binding" in json.loads(
            str(row["result_json"])
        )["error"]
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        active = anchors.active_for_cell("cell-demo")
        assert active is not None
        assert active.anchor_id == predecessor.anchor_id
        assert active.profile_alias == "max-a"
        assert active.surface_uuid == THIRD.surface_uuid

    @pytest.mark.asyncio
    async def test_watcher_timeout_sends_zero_keys_and_no_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        seed_cell(database)
        entry = trust_package(tmp_path)
        capture_trust_anchor(database, entry)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen="just a shell prompt, no dialog")
        binding = bind_demo_lead(bindings)
        confirmer = trust_confirmer(
            database, port, entry, control=control, wait_seconds=3
        )

        verdict = await confirmer.confirm_seat(binding)

        # An absent dialog is not a trust refusal: zero keys and no
        # durable trust receipt of any kind.
        assert verdict is None
        assert port.confirmed == []
        assert port.screen_reads >= 1
        assert control_operation_kinds(database) == []

    @pytest.mark.asyncio
    async def test_registered_session_skips_confirmation_watch(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        seed_cell(database)
        entry = trust_package(tmp_path)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(screen="no dialog")
        binding = bind_demo_lead(bindings)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_registrations("
                "registration_id, project_key, cell_id, session_id, "
                "profile_alias, generation, state, connected_at"
                ") VALUES ('registration-demo', 'demo', 'cell-demo', ?, "
                "'max-a', 1, 'active', ?)",
                (SESSION, NOW.isoformat()),
            )
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert verdict is None
        assert port.screen_reads == 0
        assert port.confirmed == []

    @pytest.mark.asyncio
    async def test_claim_failure_sends_zero_keys(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        class _ClaimFails(ControlOperations):
            def record(self, **kwargs: object) -> object:
                if kwargs.get("kind") == "channel.confirm_claimed":
                    raise RuntimeError("claim store down")
                return super().record(**kwargs)

        seed_cell(database)
        entry = trust_package(tmp_path)
        capture_trust_anchor(database, entry)
        control = _ClaimFails(database, events=EventStore(database))
        port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
        binding = bind_demo_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == []
        assert verdict is not None
        assert verdict.confirmed is False
        assert verdict.first_failure == "confirm_claim_failed"

    @pytest.mark.asyncio
    async def test_pane_change_between_detection_and_confirmation_sends_zero_keys(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """Sol correction a9cc6d5f packet 3, required test (1): the
        watcher detects the exact approved dialog, but the pane changes
        before confirmation — the gate's last-moment live re-read of
        the exact surface sees the change and ZERO Enter goes out; the
        durable non-success refusal records with the retained claim."""

        seed_cell(database)
        entry = trust_package(tmp_path)
        capture_trust_anchor(database, entry)
        control = ControlOperations(database, events=EventStore(database))
        port = SequencedScreenPort(
            screen_sequence=[
                f"...\n{DIALOG_TEXT}\n",  # the watcher's detection read
                "$ user typed something; the dialog is gone",  # boundary
            ]
        )
        binding = bind_demo_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == []
        assert verdict is not None
        assert verdict.confirmed is False
        assert verdict.first_failure == "final_prompt_missing"
        assert control_operation_kinds(database) == [
            "channel.confirm_claimed",
            "channel.approval_required",
        ]

    @pytest.mark.asyncio
    async def test_surface_loss_at_the_final_boundary_sends_zero_keys(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """Sol correction a9cc6d5f packet 3, required test (3): the
        exact bound surface is replaced or vanishes between detection
        and the keypress boundary, so the last-moment bounded re-read
        fails — zero keys and a durable non-success result."""

        seed_cell(database)
        entry = trust_package(tmp_path)
        capture_trust_anchor(database, entry)
        control = ControlOperations(database, events=EventStore(database))
        port = SequencedScreenPort(
            screen_sequence=[
                f"...\n{DIALOG_TEXT}\n",  # the watcher's detection read
                CmuxUnavailable("the exact surface no longer exists"),
            ]
        )
        binding = bind_demo_lead(bindings)
        confirmer = trust_confirmer(database, port, entry, control=control)

        verdict = await confirmer.confirm_seat(binding)

        assert port.confirmed == []
        assert verdict is not None
        assert verdict.confirmed is False
        assert verdict.first_failure == "final_read_failed"
        assert control_operation_kinds(database) == [
            "channel.confirm_claimed",
            "channel.approval_required",
        ]

    @pytest.mark.asyncio
    async def test_a_seat_composed_without_the_collaborator_behaves_as_today(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        port = FakePort(next_refs=[LEAD], screen=f"...\n{DIALOG_TEXT}\n")
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )

        seat = await seater(bindings, port, channel_launch=launch).ensure(
            **demo_seat(),
            classic_command=(
                f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
            ),
        )

        assert seat is not None
        assert port.screen_reads == 0
        assert port.confirmed == []

    @pytest.mark.asyncio
    async def test_the_trigger_retries_a_reused_pending_channel_binding(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        port = FakePort(next_refs=[LEAD])
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )
        trigger = FakeTrustTrigger()
        ensure = seater(
            bindings, port, channel_launch=launch, channel_trust=trigger
        )

        first = await ensure.ensure(
            **demo_seat(),
            classic_command=(
                f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
            ),
        )
        second = await ensure.ensure(
            **demo_seat(),
            classic_command=(
                f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
            ),
        )

        # Recovery reuses the exact binding and retries its bounded trust
        # transition; the real confirmer returns immediately once registered.
        assert second.binding_id == first.binding_id
        assert [b.binding_id for b in trigger.calls] == [
            first.binding_id,
            first.binding_id,
        ]

    @pytest.mark.asyncio
    async def test_a_trigger_failure_never_breaks_the_seat(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        port = FakePort(next_refs=[LEAD])
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )
        trigger = FakeTrustTrigger(error=RuntimeError("watcher exploded"))

        seat = await seater(
            bindings, port, channel_launch=launch, channel_trust=trigger
        ).ensure(
            **demo_seat(),
            classic_command=(
                f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
            ),
        )

        assert seat is not None
        assert len(trigger.calls) == 1
        assert bindings.active_lead("cell-demo") is not None

    @pytest.mark.asyncio
    async def test_a_channel_less_seat_never_triggers_the_gate(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        trigger = FakeTrustTrigger()
        # A launcher failure drains to the bare classic command; the
        # bare seat carries no dev-channel dialog to confirm.
        port = FakePort(next_refs=[LEAD, FRESH])
        failing = FakeChannelLaunch(error=FileNotFoundError("no build"))
        await seater(
            bindings, port, channel_launch=failing, channel_trust=trigger
        ).ensure(
            **demo_seat(),
            classic_command=(
                f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
            ),
        )
        # And a plain classic seat with no launcher composed at all.
        rotated = "88888888-8888-4888-8888-888888888888"
        await seater(bindings, port, channel_trust=trigger).ensure(
            **demo_seat(cell_id="cell-other", session_id=rotated),
            classic_command=(
                f"claude --session-id {rotated} {SKIP_PERMISSIONS_FLAG}"
            ),
        )

        assert trigger.calls == []
        assert port.confirmed == []

    @pytest.mark.asyncio
    async def test_an_active_artifact_missing_its_entry_blocks_the_channel(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """Sol correction f0a5a403 (packet 2), launch side: with an
        ACTIVE runtime recorded but its sidecar entry missing, the seat
        launches channel-less with the existing actionable
        channel.blocked receipt — the mutable repo_root checkout build
        is present and still never executed."""

        from hermes_orchestrator.channel_hub import ChannelLauncher
        from hermes_orchestrator.runtime import resolve_sidecar_entry

        repo_root = tmp_path / "repo"
        mutable = repo_root / "channels/hermes-control/dist/src/main.js"
        mutable.parent.mkdir(parents=True)
        mutable.write_text("// mutable checkout bytes\n", encoding="utf-8")
        state_dir = tmp_path / "state"
        artifact = state_dir / "runtimes" / "cafe"
        artifact.mkdir(parents=True)  # no sidecar inside this artifact
        (state_dir / "runtimes" / "ACTIVE").write_text(
            str(artifact), encoding="utf-8"
        )

        launcher = ChannelLauncher(
            state_dir=state_dir,
            capabilities=None,  # unreachable: the entry check fails first
            sidecar_entry=resolve_sidecar_entry(
                repo_root=repo_root, state_dir=state_dir
            ),
            node_binary=Path("/usr/bin/true"),
        )
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(next_refs=[LEAD])

        seat = await seater(
            bindings, port, channel_launch=launcher, control=control
        ).ensure(
            **demo_seat(),
            classic_command=(
                f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
            ),
        )

        assert seat is not None
        [created] = port.created
        assert created["command"] == (
            f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
        )
        assert str(mutable) not in str(created["command"])
        [receipt] = control.pending_for_session(SESSION)
        assert receipt.kind == "channel.blocked"
        assert "sidecar build is missing" in str(
            receipt.result["launcher_error"]
        )


# --------------------------------------------------------------------
# Restart recovery fails closed on channel trust (Sol correction
# c5600e31): unlike the seater's best-effort one-shot trigger, a
# restart-recovered lead may not sit active/classic in durable state
# until it completes the same bounded channel-trust confirmation and
# registration path normal seating runs.
# --------------------------------------------------------------------


class TestReconcilerChannelTrust:
    @pytest.mark.asyncio
    async def test_restart_recovery_confirms_trust_before_going_active(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """The exact same bounded watch-then-gate path normal seating
        triggers now runs for the restart-recovered successor: the
        anchor trusted on the dying seat's own surface (LEAD) is
        carried forward to the freshly created replacement surface
        (FRESH) — the INFRA-208 rebind-and-confirm mechanics
        ``ChannelTrustConfirmer`` already provides — and the seat only
        stays active/classic once that gate presses the one Enter."""

        seed_cell(database)
        bind_demo_lead(bindings)
        entry = trust_package(tmp_path)
        capture_trust_anchor(database, entry)  # anchored to LEAD's surface
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(next_refs=[FRESH], screen=f"...\n{DIALOG_TEXT}\n")
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )
        confirmer = trust_confirmer(database, port, entry, control=control)

        report = await reconciler(
            bindings,
            port,
            channel_launch=launch,
            control=control,
            channel_trust=confirmer,
        ).reconcile()

        successor = bindings.active_lead("cell-demo")
        assert successor is not None
        assert successor.state == "active"
        assert successor.ref == FRESH
        assert bindings.is_classic(successor.binding_id, SESSION) is True
        assert report.replaced == (successor.binding_id,)
        assert report.lost == ()
        # The Enter landed on the exact bound (new) surface, never the
        # dead predecessor's.
        assert port.confirmed == [FRESH]
        assert control_operation_kinds(database) == [
            "channel.confirm_claimed",
            "channel.auto_confirmed",
        ]
        anchors = ChannelTrustAnchors(database, events=EventStore(database))
        active_anchor = anchors.active_for_cell("cell-demo")
        assert active_anchor is not None
        assert active_anchor.surface_uuid == FRESH.surface_uuid
        assert active_anchor.session_id == SESSION

    @pytest.mark.asyncio
    async def test_a_timed_out_confirmation_leaves_no_active_binding(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
    ) -> None:
        """The bounded watch never sees the dialog (``confirm_seat``
        returns ``None``): exactly as unproven as an explicit refusal,
        so the successor is recorded lost, never active/classic, with
        one durable actionable ``channel.blocked`` receipt."""

        bind_demo_lead(bindings)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(next_refs=[FRESH])
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )
        trigger = FakeTrustTrigger()  # always returns None

        report = await reconciler(
            bindings,
            port,
            channel_launch=launch,
            control=control,
            channel_trust=trigger,
        ).reconcile()

        assert report.replaced == ()
        [lost_id] = report.lost
        assert bindings.get(lost_id).state == "lost"
        assert bindings.active_lead("cell-demo") is None
        # No stale classic-seat evidence survives an unproven
        # confirmation, and the exact replacement workspace — never the
        # dead predecessor's — is closed through the port.
        assert bindings.is_classic(lost_id, SESSION) is False
        assert port.closed == [FRESH.workspace_uuid]
        # The trust trigger saw the exact successor binding — the new
        # surface, not the dead predecessor's.
        [seen] = trigger.calls
        assert seen.binding_id == lost_id
        assert seen.ref == FRESH
        [receipt] = control.pending_for_session(SESSION)
        assert receipt.kind == "channel.blocked"
        assert "CHANNEL TRUST UNCONFIRMED" in str(receipt.reason)
        assert receipt.result["successor_binding_id"] == lost_id

    @pytest.mark.asyncio
    async def test_a_raising_trigger_leaves_no_active_binding(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
    ) -> None:
        bind_demo_lead(bindings)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(next_refs=[FRESH])
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )
        trigger = FakeTrustTrigger(error=RuntimeError("watcher exploded"))

        report = await reconciler(
            bindings,
            port,
            channel_launch=launch,
            control=control,
            channel_trust=trigger,
        ).reconcile()

        assert report.replaced == ()
        [lost_id] = report.lost
        assert bindings.active_lead("cell-demo") is None
        assert bindings.is_classic(lost_id, SESSION) is False
        assert port.closed == [FRESH.workspace_uuid]
        [receipt] = control.pending_for_session(SESSION)
        assert receipt.kind == "channel.blocked"
        assert receipt.result["trigger_error"] == "watcher exploded"

    @pytest.mark.asyncio
    async def test_a_refused_verdict_leaves_no_active_binding(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """The dialog appears but the gate's own full re-derivation
        refuses it (content drift here): a non-confirmed
        ``TrustVerdict``, not ``None`` — handled identically."""

        seed_cell(database)
        bind_demo_lead(bindings)
        entry = trust_package(tmp_path)
        capture_trust_anchor(database, entry)
        # The build at this same path changed after the anchor was
        # trusted, so the gate's content re-derivation refuses.
        entry.write_text("console.log('a different build');\n", encoding="utf-8")
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(next_refs=[FRESH], screen=f"...\n{DIALOG_TEXT}\n")
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )
        confirmer = trust_confirmer(database, port, entry, control=control)

        report = await reconciler(
            bindings,
            port,
            channel_launch=launch,
            control=control,
            channel_trust=confirmer,
        ).reconcile()

        assert report.replaced == ()
        [lost_id] = report.lost
        assert bindings.active_lead("cell-demo") is None
        assert port.confirmed == []
        assert bindings.is_classic(lost_id, SESSION) is False
        assert port.closed == [FRESH.workspace_uuid]
        # The gate's own refusal receipt still records; the reconciler
        # adds its own seat-level channel.blocked receipt on top.
        assert "channel.approval_required" in control_operation_kinds(database)
        assert "channel.blocked" in control_operation_kinds(database)

    @pytest.mark.asyncio
    async def test_a_launcher_without_a_trust_trigger_fails_closed(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
    ) -> None:
        """A reconciler composed with a channel launcher but no
        ``channel_trust`` collaborator can never obtain proof of trust
        either, so restart recovery fails exactly the same way as a
        timed-out or refused confirmation."""

        bind_demo_lead(bindings)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(next_refs=[FRESH])
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )

        report = await reconciler(
            bindings, port, channel_launch=launch, control=control
        ).reconcile()

        assert report.replaced == ()
        [lost_id] = report.lost
        assert bindings.active_lead("cell-demo") is None
        assert bindings.is_classic(lost_id, SESSION) is False
        assert port.closed == [FRESH.workspace_uuid]
        [receipt] = control.pending_for_session(SESSION)
        assert receipt.kind == "channel.blocked"
        assert "CHANNEL TRUST UNCONFIRMED" in str(receipt.reason)

    @pytest.mark.asyncio
    async def test_classic_evidence_is_recorded_only_after_a_confirmed_verdict(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
    ) -> None:
        """Sol correction 57c46faa (packet 2): classic evidence must
        never exist before the trust trigger returns a confirmed
        verdict — recording it up front would let a failed or
        unproven confirmation leave stale classic evidence behind."""

        bind_demo_lead(bindings)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(next_refs=[FRESH])
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )
        observed: dict[str, object] = {}

        class OrderingTrigger:
            async def confirm_seat(self, binding: object) -> TrustVerdict:
                # The successor is already the active binding by the
                # time trust is checked, but classic evidence must not
                # exist yet.
                observed["binding_id"] = binding.binding_id
                observed["active_before_confirm"] = (
                    bindings.active_lead("cell-demo").binding_id
                    == binding.binding_id
                )
                observed["classic_before_confirm"] = bindings.is_classic(
                    binding.binding_id, SESSION
                )
                return TrustVerdict(confirmed=True, anchor_id="anchor-1")

        report = await reconciler(
            bindings,
            port,
            channel_launch=launch,
            control=control,
            channel_trust=OrderingTrigger(),
        ).reconcile()

        successor_id = observed["binding_id"]
        assert report.replaced == (successor_id,)
        assert observed["active_before_confirm"] is True
        assert observed["classic_before_confirm"] is False
        assert bindings.is_classic(successor_id, SESSION) is True
        assert bindings.get(successor_id).state == "active"

    @pytest.mark.asyncio
    async def test_a_workspace_closure_failure_retains_residual_ownership(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
    ) -> None:
        """When trust is unconfirmed AND the compensated close cannot
        be confirmed either, the binding must not be marked lost
        outright — it is held as residual ownership evidence, exposing
        no active or classic seat, until a later reconciliation pass
        reclaims the exact surface."""

        bind_demo_lead(bindings)
        control = ControlOperations(database, events=EventStore(database))
        port = FakePort(
            next_refs=[FRESH],
            fail={"close_workspace": CmuxUnavailable("cmux socket busy")},
        )
        launch = FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION}.mcp.json")
        )
        trigger = FakeTrustTrigger()  # always returns None (unconfirmed)

        report = await reconciler(
            bindings,
            port,
            channel_launch=launch,
            control=control,
            channel_trust=trigger,
        ).reconcile()

        assert report.replaced == ()
        assert report.lost == ()
        assert bindings.active_lead("cell-demo") is None
        [seen] = trigger.calls
        successor_id = seen.binding_id
        successor = bindings.get(successor_id)
        assert successor.state == "residual"
        assert successor.ref == FRESH
        assert bindings.is_classic(successor_id, SESSION) is False
        # The close was attempted but never confirmed — the workspace
        # is not recorded closed.
        assert port.closed == []

        # A later reconciliation pass, once cmux can confirm the close,
        # reclaims the exact residual surface instead of leaking it.
        port.fail.pop("close_workspace")
        port.live.add(FRESH)
        second_report = await reconciler(
            bindings,
            port,
            channel_launch=launch,
            control=control,
            channel_trust=FakeTrustTrigger(),
        ).reconcile()

        assert successor_id in second_report.reclaimed
        assert bindings.get(successor_id).state == "closed"
        assert port.closed == [FRESH.workspace_uuid]

    @pytest.mark.asyncio
    async def test_normal_seating_and_restart_recovery_bind_identical_identity(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
    ) -> None:
        """Both paths hand the exact same trigger the exact same
        binding-identity fields — cell, session, and profile — for the
        one launch this cell owns; only the surface identity differs
        because restart recovery necessarily creates a new workspace."""

        normal_trigger = FakeTrustTrigger()
        seat_port = FakePort(next_refs=[LEAD])
        seated = await seater(
            bindings,
            seat_port,
            channel_launch=FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            ),
            control=ControlOperations(database, events=EventStore(database)),
            channel_trust=normal_trigger,
        ).ensure(
            **demo_seat(),
            classic_command=(
                f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
            ),
        )
        [normal_seen] = normal_trigger.calls
        assert normal_seen.binding_id == seated.binding_id

        recovery_trigger = FakeTrustTrigger()
        recovery_port = FakePort(next_refs=[FRESH])
        await reconciler(
            bindings,
            recovery_port,
            channel_launch=FakeChannelLaunch(
                config=Path(f"/state/channels/{SESSION}.mcp.json")
            ),
            control=ControlOperations(database, events=EventStore(database)),
            channel_trust=recovery_trigger,
        ).reconcile()
        [recovery_seen] = recovery_trigger.calls

        assert normal_seen.cell_id == recovery_seen.cell_id == "cell-demo"
        assert normal_seen.session_id == recovery_seen.session_id == SESSION
        assert normal_seen.profile_alias == recovery_seen.profile_alias == "max-a"
        assert normal_seen.project_key == recovery_seen.project_key == "demo"
        # Only the surface identity differs — a genuinely new workspace.
        assert normal_seen.ref == LEAD
        assert recovery_seen.ref == FRESH


def _dead_lead_sweep(
    database: Database,
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    *,
    control: ControlOperations | None = None,
    leases: object | None = None,
    worker_alive: bool | None = True,
) -> CmuxDeadLeadSweep:
    """The sweep with its worker probe injected, never a live ``ps``.

    ``worker_alive`` is the tri-state answer the injected probe returns
    for every session: ``True`` (running), ``False`` (definitively
    absent) or ``None`` (unknown). It defaults to ``True`` so the
    surface-only tests keep measuring exactly the surface probe.
    """

    return CmuxDeadLeadSweep(
        bindings=bindings,
        port=port,
        database=database,
        events=EventStore(database),
        control=control,
        leases=leases,
        worker_alive=lambda _session_id: worker_alive,
    )


def _cell_state(database: Database, cell_id: str) -> str:
    row = database.execute(
        "SELECT state FROM project_cells WHERE cell_id = ?", (cell_id,)
    ).fetchone()
    return str(row["state"])


@pytest.mark.asyncio
async def test_dead_lead_sweep_retires_the_exact_dead_seat(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-198 (observed live 2026-09-01): harness workspace
    87B8378D was closed and its Claude PID exited, yet more than two
    daemon ticks later cell 8369559d and its binding were still
    ``active``, so no replacement could be launched. The cmux
    reconciler probes for exactly this, but runs ONCE at daemon
    startup, so a lead that dies mid-run stays active until the next
    restart. The per-tick sweep retires the exact dead identity."""

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort()
    binding = bind_demo_lead(bindings)
    # The surface is absent: the workspace was closed and the PID exited.
    assert LEAD not in port.live

    retired = await _dead_lead_sweep(
        database, bindings, port, control=control, worker_alive=False
    ).tick()

    assert retired == (binding.binding_id,)
    assert bindings.active_lead("cell-demo") is None
    assert _cell_state(database, "cell-demo") == "failed"
    assert control_operation_kinds(database) == ["lead.dead_worker_retired"]


@pytest.mark.asyncio
async def test_dead_lead_sweep_still_retires_while_system_wound_down(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-330: ``CmuxDeadLeadSweep`` never seats, binds, or launches
    a replacement -- it only ever retires the dead cell's own binding
    -- so it keeps doing exactly that, unconditionally, while the
    durable system operating state is not "on"; retiring a dead cell is
    exactly the "safely off" progress wind-down wants. (The replacement
    itself is seated later by a separate, explicit ``start-lane``
    dispatch outside this sweep, which is where the "spawn a
    replacement" half of the contract is held.)"""

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort()
    binding = bind_demo_lead(bindings)
    assert LEAD not in port.live

    request_wind_down(
        database,
        events=EventStore(database),
        actor="operator",
        reason="test off",
    )

    retired = await _dead_lead_sweep(
        database, bindings, port, control=control, worker_alive=False
    ).tick()

    assert retired == (binding.binding_id,)
    assert bindings.active_lead("cell-demo") is None
    assert _cell_state(database, "cell-demo") == "failed"
    assert control_operation_kinds(database) == ["lead.dead_worker_retired"]
    # Nothing was ever seated, bound, or launched for a replacement --
    # the sweep has no such capability, held or not.
    assert port.created == []
    assert port.resumes == []


@pytest.mark.asyncio
async def test_dead_lead_sweep_retires_nothing_when_cmux_is_unreachable(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """The regression that matters most: absence must be a SUCCESSFUL
    probe's answer. A denied or unreachable socket must never read as
    "every worker died" -- that would tear down healthy seats on a
    transient cmux hiccup, on every tick."""

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort(deny=True)
    binding = bind_demo_lead(bindings)

    retired = await _dead_lead_sweep(
        database, bindings, port, control=control
    ).tick()

    assert retired == ()
    live = bindings.active_lead("cell-demo")
    assert live is not None
    assert live.binding_id == binding.binding_id
    assert _cell_state(database, "cell-demo") == "active"
    assert control_operation_kinds(database) == []


@pytest.mark.asyncio
async def test_dead_lead_sweep_leaves_a_live_seat_untouched(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A seat whose surface answers the probe is healthy and must be
    left exactly as found -- the sweep repairs residue, it does not
    recycle working leads."""

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort(live={LEAD})
    binding = bind_demo_lead(bindings)

    retired = await _dead_lead_sweep(
        database, bindings, port, control=control
    ).tick()

    assert retired == ()
    live = bindings.active_lead("cell-demo")
    assert live is not None
    assert live.binding_id == binding.binding_id
    assert _cell_state(database, "cell-demo") == "active"
    assert control_operation_kinds(database) == []


@pytest.mark.asyncio
async def test_dead_lead_sweep_does_not_retire_a_running_worker_after_workspace_rebuild(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A cmux restart may move the same surface into a new workspace.

    The exact managed Claude session is stronger evidence than the stale
    workspace UUID.  A live worker must keep its cell available for the
    sidecar to reconnect instead of being retired as a dead lead.
    """

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort(live={REBOOTED_WORKSPACE})
    binding = bind_demo_lead(bindings)

    retired = await _dead_lead_sweep(
        database, bindings, port, control=control, worker_alive=True
    ).tick()

    assert retired == ()
    assert bindings.active_lead("cell-demo") == binding
    assert _cell_state(database, "cell-demo") == "active"
    assert control_operation_kinds(database) == []


def test_exact_surviving_failed_lead_can_be_readopted_without_relaunch(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Crash recovery reclaims the exact surviving worker generation.

    The dead sweep may have committed its old behavior before the worker
    check.  If the classic seat, cell, worker binding, session, profile,
    generation, and surface all still agree, Hermes restores ownership of
    that same seat rather than launching a competing lead.
    """

    seed_cell(database)
    binding = bind_demo_lead(bindings)
    bindings.record_classic(binding.binding_id, SESSION)
    database.execute(
        "INSERT INTO worker_bindings("
        "binding_id, cell_id, generation, session_id, profile_alias, "
        "cmux_surface_uuid, state, bound_at) "
        "VALUES ('worker-1', 'cell-demo', 1, ?, 'max-a', ?, 'active', ?)",
        (SESSION, LEAD.surface_uuid, NOW.isoformat()),
    )
    bindings.mark_closed(binding.binding_id, reason="dead_worker_surface_missing")
    database.execute(
        "UPDATE project_cells SET state = 'failed' WHERE cell_id = 'cell-demo'"
    )

    candidates = bindings.recoverable_failed_leads("demo")
    assert tuple(item.binding_id for item in candidates) == (binding.binding_id,)

    restored = bindings.adopt_failed_lead(
        binding.binding_id,
        ref=REBOOTED_WORKSPACE,
        reason="surviving_worker_readopted",
    )

    assert restored.state == "active"
    assert restored.ref == REBOOTED_WORKSPACE
    assert restored.generation == binding.generation
    assert _cell_state(database, "cell-demo") == "active"
    lease = database.execute(
        "SELECT project_key, lane_role, state FROM profile_leases "
        "WHERE profile_alias = 'max-a'"
    ).fetchone()
    assert lease is not None
    assert tuple(lease) == ("demo", "development", "active")


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        # Exactly one managed process for this session: alive.
        ([f"claude --resume {SESSION} --dangerously-skip-permissions"], True),
        # ``ps`` succeeded and nothing matched: the ONLY definitive
        # absence, and the only answer a caller may retire on.
        (["/bin/zsh -l", f"claude --resume {SESSION_2}"], False),
        # Two matches: ambiguous, so no single root can be identified.
        (
            [
                f"claude --resume {SESSION}",
                f"claude --session-id {SESSION} --print",
            ],
            None,
        ),
    ],
)
def test_managed_claude_worker_alive_is_tri_state(
    monkeypatch: pytest.MonkeyPatch, lines: list[str], expected: bool | None
) -> None:
    """The primitive the sweep and ``start-lane`` both decide on.
    ``live_claude_argv`` collapses "absent" and "unmeasurable" into the
    same empty list; retirement destroys durable state, so it needs the
    two kept apart."""

    import subprocess

    from hermes_orchestrator import cmux_surfaces

    monkeypatch.setattr(
        cmux_surfaces.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["ps"], returncode=0, stdout="\n".join(lines)
        ),
    )

    assert managed_claude_worker_alive(SESSION) is expected


def test_managed_claude_worker_alive_is_unknown_when_ps_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A measurement that could not run is not evidence of a dead
    worker -- it must read as unknown, never as a definitive absence."""

    from hermes_orchestrator import cmux_surfaces

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("ps unavailable")

    monkeypatch.setattr(cmux_surfaces.subprocess, "run", _boom)

    assert managed_claude_worker_alive(SESSION) is None


def test_live_claude_argv_preserves_an_argument_containing_spaces(
    tmp_path: Path,
) -> None:
    """The settings JSON is one argv token even though its hook commands
    contain spaces; trust comparison must not reconstruct it with split."""

    import subprocess
    import sys
    import time

    probe = tmp_path / "claude_probe.py"
    probe.write_text("import time; time.sleep(10)\n", encoding="utf-8")
    expected = [
        sys.executable,
        str(probe),
        "--settings",
        '{"command":"cmux hooks claude session-start"}',
        "--session-id",
        SESSION,
    ]
    process = subprocess.Popen(expected)
    try:
        time.sleep(0.05)
        actual = live_claude_argv(SESSION)
        assert len(actual) == len(expected)
        assert actual[1:] == expected[1:]
    finally:
        process.terminate()
        process.wait(timeout=5)


@pytest.mark.asyncio
async def test_dead_lead_sweep_retires_a_live_surface_whose_worker_is_gone(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """The exact observed INFRA-198 failure: cmux workspace C39EBCDC /
    surface F5B1BD55 still EXISTED, but ``claude --resume 9b539c86``
    had exited with "No conversation found" and the pane was a bare
    shell prompt. The sweep's only liveness test was
    ``surface_alive``, which answered True forever, so the corpse was
    never retired and ``start-lane`` kept reporting ``already_running``
    for it. A definitively absent worker must condemn the seat even
    while its surface answers."""

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    # The surface is alive -- exactly as observed live.
    port = FakePort(live={LEAD})
    binding = bind_demo_lead(bindings)

    retired = await _dead_lead_sweep(
        database, bindings, port, control=control, worker_alive=False
    ).tick()

    assert retired == (binding.binding_id,)
    assert bindings.active_lead("cell-demo") is None
    assert _cell_state(database, "cell-demo") == "failed"
    assert control_operation_kinds(database) == ["lead.dead_worker_retired"]
    # The receipt names WHICH signal condemned the seat, so an operator
    # can tell a closed workspace from a dead worker inside a live one.
    row = database.execute(
        "SELECT result_json FROM control_operations "
        "WHERE kind = 'lead.dead_worker_retired'"
    ).fetchone()
    assert json.loads(str(row["result_json"]))["condemning_signal"] == "worker_absent"


@pytest.mark.asyncio
async def test_dead_lead_sweep_keeps_a_seat_whose_worker_liveness_is_unknown(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """The regression that guards the fix: the worker probe is
    tri-state, and only its definitive ``False`` may retire anything.
    ``None`` means ``ps`` failed or matched ambiguously -- retiring on
    that would tear down every healthy seat at once on a transient
    hiccup, on every tick."""

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort(live={LEAD})
    binding = bind_demo_lead(bindings)

    retired = await _dead_lead_sweep(
        database, bindings, port, control=control, worker_alive=None
    ).tick()

    assert retired == ()
    live = bindings.active_lead("cell-demo")
    assert live is not None
    assert live.binding_id == binding.binding_id
    assert _cell_state(database, "cell-demo") == "active"
    assert control_operation_kinds(database) == []


@pytest.mark.asyncio
async def test_dead_lead_sweep_stops_on_a_mid_pass_cmux_failure(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """cmux failing partway through is not evidence about anything it
    never probed: the pass ends and every unprobed binding keeps its
    durable state for the next tick."""

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort(fail={"surface_alive": CmuxError("cmux went away")})
    binding = bind_demo_lead(bindings)

    retired = await _dead_lead_sweep(
        database, bindings, port, control=control
    ).tick()

    assert retired == ()
    live = bindings.active_lead("cell-demo")
    assert live is not None
    assert live.binding_id == binding.binding_id
    assert _cell_state(database, "cell-demo") == "active"


def test_retire_dead_lead_cell_retires_a_stale_lead_binding(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-219 (observed live): the harness lead's cmux pane
    survived while its Claude process exited. Seat-restore correctly
    refused to reactivate the dead worker, leaving the binding
    ``stale`` -- which made the cell invisible to ``tick()``, whose
    sweep only iterates ACTIVE lead bindings. ``retire_dead_lead_cell``
    is the cell-scoped retirement ``start-lane`` calls instead, after
    measuring the dead worker itself; it must never touch
    ``lead_assignments``."""

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    binding = bind_demo_lead(bindings)
    database.execute(
        "UPDATE cmux_surface_bindings SET state = 'stale' "
        "WHERE binding_id = ?",
        (binding.binding_id,),
    )
    database.execute(
        "INSERT INTO profile_leases("
        "profile_alias, project_key, lane_role, state, acquired_at) "
        "VALUES ('max-a', 'demo', 'development', 'active', ?)",
        (NOW.isoformat(),),
    )
    database.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, created_at, updated_at) VALUES ("
        "'assign-1', 1, 'demo', 'issue-1', 'cell-demo', ?, 'max-a', "
        "'instr-1', 'dispatch', 'published', ?, ?)",
        (SESSION, NOW.isoformat(), NOW.isoformat()),
    )

    retired = _dead_lead_sweep(
        database, bindings, FakePort(), control=control
    ).retire_dead_lead_cell("cell-demo")

    assert retired is True
    # Only an ACTIVE binding is closed; this one was already 'stale'
    # (seat-restore's own refusal) and is left exactly as found.
    assert bindings.get(binding.binding_id).state == "stale"
    assert _cell_state(database, "cell-demo") == "failed"
    lease_row = database.execute(
        "SELECT 1 FROM profile_leases "
        "WHERE project_key = 'demo' AND lane_role = 'development'"
    ).fetchone()
    assert lease_row is None
    assert control_operation_kinds(database) == ["lead.dead_worker_retired"]
    result = json.loads(
        str(
            database.execute(
                "SELECT result_json FROM control_operations "
                "WHERE kind = 'lead.dead_worker_retired'"
            ).fetchone()["result_json"]
        )
    )
    assert result["condemning_signal"] == "worker_absent"
    # The versioned assignment packet is untouched -- this is a seat
    # retirement, never a durable-assignment mutation.
    assignment_row = database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = 'assign-1'"
    ).fetchone()
    assert assignment_row is not None
    assert str(assignment_row["state"]) == "published"


def test_retire_dead_lead_cell_retires_a_handoff_required_cell(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-271 (observed live): a dead managed lead's durable cell can
    be caught in ``handoff_required`` -- not only ``active`` -- and the
    old exact-``active``-only CAS left it occupying the project/lane
    uniqueness slot and its profile lease forever, so no replacement
    could ever be seated by ``start-lane``. Every state the runtime
    treats as occupied/live must retire."""

    seed_cell(database, state="handoff_required")
    control = ControlOperations(database, events=EventStore(database))
    binding = bind_demo_lead(bindings)
    database.execute(
        "INSERT INTO profile_leases("
        "profile_alias, project_key, lane_role, state, acquired_at) "
        "VALUES ('max-a', 'demo', 'development', 'active', ?)",
        (NOW.isoformat(),),
    )
    database.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, created_at, updated_at) VALUES ("
        "'assign-1', 1, 'demo', 'issue-1', 'cell-demo', ?, 'max-a', "
        "'instr-1', 'dispatch', 'published', ?, ?)",
        (SESSION, NOW.isoformat(), NOW.isoformat()),
    )

    retired = _dead_lead_sweep(
        database, bindings, FakePort(), control=control
    ).retire_dead_lead_cell("cell-demo")

    assert retired is True
    assert _cell_state(database, "cell-demo") == "failed"
    assert bindings.get(binding.binding_id).state == "closed"
    lease_row = database.execute(
        "SELECT 1 FROM profile_leases "
        "WHERE project_key = 'demo' AND lane_role = 'development'"
    ).fetchone()
    assert lease_row is None
    assert control_operation_kinds(database) == ["lead.dead_worker_retired"]
    event_row = database.execute(
        "SELECT payload_json FROM events "
        "WHERE aggregate_type = 'project_cell' "
        "AND event_type = 'project_cell.dead_worker_retired'"
    ).fetchone()
    assert event_row is not None
    assert json.loads(str(event_row["payload_json"]))["previous_state"] == (
        "handoff_required"
    )
    assignment_row = database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = 'assign-1'"
    ).fetchone()
    assert assignment_row is not None
    assert str(assignment_row["state"]) == "published"


def test_retire_dead_lead_cell_refuses_a_terminal_cell(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-271: a cell already in a terminal, non-occupying state
    (``failed`` -- the same as one that has already moved on, or never
    existed) is left exactly as found -- zero writes, no receipt."""

    seed_cell(database, state="failed")
    control = ControlOperations(database, events=EventStore(database))
    binding = bind_demo_lead(bindings)

    retired = _dead_lead_sweep(
        database, bindings, FakePort(), control=control
    ).retire_dead_lead_cell("cell-demo")

    assert retired is False
    assert bindings.get(binding.binding_id).state == "active"
    assert _cell_state(database, "cell-demo") == "failed"
    assert control_operation_kinds(database) == []


def test_retire_dead_lead_cell_refuses_a_foreign_cell(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-271: the cell row's ``session_id`` differs from the
    binding's -- the worker that was probed is not the one occupying
    this cell. Retirement must refuse with zero writes rather than
    tearing down a seat some other worker now owns."""

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    binding = bind_demo_lead(bindings)
    database.execute(
        "UPDATE project_cells SET session_id = ? WHERE cell_id = 'cell-demo'",
        (SESSION_2,),
    )

    retired = _dead_lead_sweep(
        database, bindings, FakePort(), control=control
    ).retire_dead_lead_cell("cell-demo")

    assert retired is False
    assert bindings.get(binding.binding_id).state == "active"
    assert _cell_state(database, "cell-demo") == "active"
    assert control_operation_kinds(database) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["active", "handoff_required", "starting", "paused"])
async def test_dead_lead_sweep_tick_retires_every_live_cell_state(
    database: Database, bindings: CmuxSurfaceBindings, state: str
) -> None:
    """INFRA-271: the tick path retires a dead lead's cell from every
    state the runtime treats as occupied/live, not only ``active`` --
    each retires exactly once with its binding closed and its
    worktree-lease cleanup claim released."""

    seed_cell(database, state=state)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort()
    binding = bind_demo_lead(bindings)

    retired = await _dead_lead_sweep(
        database, bindings, port, control=control, worker_alive=False
    ).tick()

    assert retired == (binding.binding_id,)
    assert bindings.get(binding.binding_id).state == "closed"
    assert _cell_state(database, "cell-demo") == "failed"
    assert control_operation_kinds(database) == ["lead.dead_worker_retired"]


@pytest.mark.asyncio
async def test_dead_lead_sweep_concurrent_loser_performs_zero_dependent_cleanup(
    database: Database,
    bindings: CmuxSurfaceBindings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-271: the cell's state changes between the sweep observing
    it and the CAS that would retire it -- e.g. a concurrent rotation
    or reconciliation. The CAS must lose cleanly: no binding close, no
    profile-lease delete, no retirement event, and no
    ``lead.dead_worker_retired`` receipt. This is the regression that
    guards the restructuring in :meth:`CmuxDeadLeadSweep._retire_cell`:
    the old code closed the binding and always recorded the receipt
    BEFORE the cell's own CAS, so a loser still performed dependent
    cleanup."""

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort()
    binding = bind_demo_lead(bindings)
    database.execute(
        "INSERT INTO profile_leases("
        "profile_alias, project_key, lane_role, state, acquired_at) "
        "VALUES ('max-a', 'demo', 'development', 'active', ?)",
        (NOW.isoformat(),),
    )

    sweep = _dead_lead_sweep(
        database, bindings, port, control=control, worker_alive=False
    )
    real_transaction = database.transaction

    @contextmanager
    def racing_transaction() -> Iterator[object]:
        # Between the sweep's observation of the cell's state and its
        # own CAS, a concurrent writer (another tick, a rotation, a
        # reconciliation pass) moves the cell to a different state.
        database._connection.execute(
            "UPDATE project_cells SET state = 'retired' "
            "WHERE cell_id = 'cell-demo'"
        )
        with real_transaction() as connection:
            yield connection

    monkeypatch.setattr(database, "transaction", racing_transaction)
    retired = await sweep.tick()

    assert retired == ()
    assert bindings.get(binding.binding_id).state == "active"
    lease_row = database.execute(
        "SELECT 1 FROM profile_leases "
        "WHERE project_key = 'demo' AND lane_role = 'development'"
    ).fetchone()
    assert lease_row is not None
    assert control_operation_kinds(database) == []
    event_row = database.execute(
        "SELECT 1 FROM events "
        "WHERE aggregate_type = 'project_cell' "
        "AND event_type = 'project_cell.dead_worker_retired'"
    ).fetchone()
    assert event_row is None
    assert _cell_state(database, "cell-demo") == "retired"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "concurrent_update",
    [
        "UPDATE project_cells SET session_id = '"
        + SESSION_2
        + "' WHERE cell_id = 'cell-demo'",
        "UPDATE project_cells SET profile_alias = 'max-b' "
        "WHERE cell_id = 'cell-demo'",
    ],
    ids=["session_replaced", "profile_replaced"],
)
async def test_dead_lead_sweep_identity_change_with_unchanged_state_loses(
    database: Database,
    bindings: CmuxSurfaceBindings,
    monkeypatch: pytest.MonkeyPatch,
    concurrent_update: str,
) -> None:
    """Merger correction 953f96a4 (INFRA-271): between the sweep's
    observation and its transaction, a rotation replaces the cell's
    SESSION (a replacement occupant) or its PROFILE while the state
    stays ``active``. A state-only CAS would still win, fail the
    replacement occupant's cell, close the stale binding and delete a
    profile lease derived from stale pre-transaction fields. The CAS
    must lose on identity exactly as it loses on state: zero writes."""

    seed_cell(database)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort()
    binding = bind_demo_lead(bindings)
    database.execute(
        "INSERT INTO profile_leases("
        "profile_alias, project_key, lane_role, state, acquired_at) "
        "VALUES ('max-a', 'demo', 'development', 'active', ?)",
        (NOW.isoformat(),),
    )
    sweep = _dead_lead_sweep(
        database, bindings, port, control=control, worker_alive=False
    )
    real_transaction = database.transaction

    @contextmanager
    def racing_transaction() -> Iterator[object]:
        database._connection.execute(concurrent_update)
        with real_transaction() as connection:
            yield connection

    monkeypatch.setattr(database, "transaction", racing_transaction)
    retired = await sweep.tick()

    assert retired == ()
    assert _cell_state(database, "cell-demo") == "active"
    assert bindings.get(binding.binding_id).state == "active"
    lease_row = database.execute(
        "SELECT profile_alias FROM profile_leases "
        "WHERE project_key = 'demo' AND lane_role = 'development'"
    ).fetchone()
    assert lease_row is not None and str(lease_row["profile_alias"]) == "max-a"
    assert control_operation_kinds(database) == []
    event_row = database.execute(
        "SELECT 1 FROM events WHERE aggregate_type = 'project_cell' "
        "AND event_type = 'project_cell.dead_worker_retired'"
    ).fetchone()
    assert event_row is None
    # The cell-scoped caller loses the same race the same way.
    monkeypatch.setattr(database, "transaction", real_transaction)
    database.execute(
        "UPDATE project_cells SET session_id = ?, profile_alias = 'max-a' "
        "WHERE cell_id = 'cell-demo'",
        (SESSION,),
    )
    monkeypatch.setattr(database, "transaction", racing_transaction)
    assert sweep.retire_dead_lead_cell("cell-demo") is False
    assert _cell_state(database, "cell-demo") == "active"
    assert control_operation_kinds(database) == []


def test_release_issue_lease_follows_the_claim_over_a_misleading_assignment(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-222: ``lead_assignments`` is a delivery ledger, not an
    ownership record. The newest live (non-superseded) assignment for
    this cell/session names a DIFFERENT issue than the one the cell's
    durable work claim says it owns -- exactly the shape a
    superseded-then-republished packet sequence leaves behind. The
    cleanup claim released must be the CLAIM's lane, never whichever
    lane the assignment happens to point at."""

    from hermes_orchestrator.work_claims import WorkClaims
    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    seed_cell(database)
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    claimed_lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="issue-claim",
            repo_path="/repos/demo",
            path="/repos/demo/lane-claim",
            branch="feature/claim",
            remote="origin",
        )
    )
    other_lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="issue-other",
            repo_path="/repos/demo",
            path="/repos/demo/lane-other",
            branch="feature/other",
            remote="origin",
        )
    )
    stamp = NOW.isoformat()
    for lease_id, owner in (
        (claimed_lease.lease_id, "owner-claim"),
        (other_lease.lease_id, "owner-other"),
    ):
        database.execute(
            "UPDATE worktree_leases SET state = 'reclaiming', "
            "cleanup_owner = ?, cleanup_claimed_at = ?, updated_at = ? "
            "WHERE lease_id = ?",
            (owner, stamp, stamp, lease_id),
        )
    WorkClaims(database, events=events).open(
        project_key="demo",
        issue_id="issue-claim",
        cell_id="cell-demo",
        role="development",
    )
    # The newest live assignment for this exact cell/session names the
    # OTHER issue and is NOT superseded -- a plain "latest assignment"
    # read would release the wrong lane.
    database.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, created_at, updated_at) VALUES ("
        "'assign-1', 1, 'demo', 'issue-other', 'cell-demo', ?, 'max-a', "
        "'instr-1', 'dispatch', 'published', ?, ?)",
        (SESSION, stamp, stamp),
    )

    sweep = _dead_lead_sweep(database, bindings, FakePort(), leases=leases)
    released = sweep._release_issue_lease("demo", "cell-demo", SESSION)

    assert released == claimed_lease.lease_id
    assert leases.get(claimed_lease.lease_id).state == "checkpointed"
    assert leases.get(claimed_lease.lease_id).cleanup_owner is None
    # The other lane's cleanup claim -- the one the assignment named --
    # is left exactly as found.
    assert leases.get(other_lease.lease_id).state == "reclaiming"
    assert leases.get(other_lease.lease_id).cleanup_owner == "owner-other"


def test_release_issue_lease_falls_back_to_the_assignment_when_no_claim_exists(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Pre-backfill safety: a cell with no work claim at all yet is
    still resolved from its live ``lead_assignments`` row, exactly as
    before INFRA-222."""

    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    seed_cell(database)
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="issue-assigned",
            repo_path="/repos/demo",
            path="/repos/demo/lane-assigned",
            branch="feature/assigned",
            remote="origin",
        )
    )
    stamp = NOW.isoformat()
    database.execute(
        "UPDATE worktree_leases SET state = 'reclaiming', "
        "cleanup_owner = 'owner-1', cleanup_claimed_at = ?, updated_at = ? "
        "WHERE lease_id = ?",
        (stamp, stamp, lease.lease_id),
    )
    database.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, created_at, updated_at) VALUES ("
        "'assign-1', 1, 'demo', 'issue-assigned', 'cell-demo', ?, 'max-a', "
        "'instr-1', 'dispatch', 'published', ?, ?)",
        (SESSION, stamp, stamp),
    )
    assert database.scalar("SELECT count(*) FROM work_claims") == 0

    sweep = _dead_lead_sweep(database, bindings, FakePort(), leases=leases)
    released = sweep._release_issue_lease("demo", "cell-demo", SESSION)

    assert released == lease.lease_id
    assert leases.get(lease.lease_id).state == "checkpointed"


# -- relaunched trusted seat restoration (INFRA-198) ---------------------


def restoring_reconciler(
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    *,
    worker_alive: Callable[[str], bool | None],
) -> CmuxSurfaceReconciler:
    return CmuxSurfaceReconciler(
        bindings=bindings,
        port=port,
        project_paths={"demo": Path("/repos/demo")},
        profile_dirs=FakeProfileDirs({"max-a": Path("/profiles/max-a")}),
        environ={},
        worker_alive=worker_alive,
    )


def relaunched_seat_shape(
    database: Database, bindings: CmuxSurfaceBindings
) -> tuple[str, str]:
    """The observed post-reboot shape (2026-09-01): the relaunched
    seat's own binding is stale, the recovery attempt's successor is
    lost as channel_trust_unconfirmed, and no active lead remains --
    while the cell still names exactly this session and profile."""

    seed_cell(database)
    original = bind_demo_lead(bindings)
    successor = bindings.replace(
        original.binding_id, FRESH, reason="surface_missing"
    )
    bindings.mark_lost(
        successor.binding_id, reason="channel_trust_unconfirmed"
    )
    return str(original.binding_id), str(successor.binding_id)


#: The reboot re-mints only the workspace uuid around the surviving
#: surface (observed live 2026-09-01: workspace 29DBF6DA... became
#: A6011199... while surface A9289997... survived).
REBOOTED_WORKSPACE = CmuxSurfaceRef(
    workspace_uuid="bbbbbbbb-cccc-4ccc-8ccc-cccccccccccc",
    surface_uuid=LEAD.surface_uuid,
)


@pytest.mark.asyncio
async def test_reconcile_restores_relaunched_trusted_seat(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """A reboot-relaunched seat whose pane, process, and proven anchor
    all still hold is restored to active without any relaunch, new
    workspace, or capability regeneration — even though the reboot
    re-minted the workspace uuid around the surviving surface — so its
    existing sidecar registers with the generation it already carries."""

    entry = trust_package(tmp_path)
    capture_trust_anchor(database, entry)
    original_id, lost_id = relaunched_seat_shape(database, bindings)
    port = FakePort(live={REBOOTED_WORKSPACE})
    report = await restoring_reconciler(
        bindings, port, worker_alive=lambda _session: True
    ).reconcile()
    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert active.binding_id == original_id
    assert active.generation == 1
    assert active.ref == REBOOTED_WORKSPACE
    assert original_id in report.replaced
    assert bindings.get(lost_id).state == "lost"
    assert port.created == []


@pytest.mark.asyncio
async def test_relaunched_seat_stays_stale_without_live_worker(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    entry = trust_package(tmp_path)
    capture_trust_anchor(database, entry)
    original_id, _lost_id = relaunched_seat_shape(database, bindings)
    port = FakePort(live={LEAD})
    for verdict in (False, None):
        await restoring_reconciler(
            bindings, port, worker_alive=lambda _session, v=verdict: v
        ).reconcile()
        assert bindings.active_lead("cell-demo") is None
    def raising(_session: str) -> bool:
        raise RuntimeError("ps unavailable")
    await restoring_reconciler(
        bindings, port, worker_alive=raising
    ).reconcile()
    assert bindings.active_lead("cell-demo") is None
    assert bindings.get(original_id).state == "stale"


@pytest.mark.asyncio
async def test_relaunched_seat_stays_stale_without_matching_proven_anchor(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """An anchor bound to a DIFFERENT surface (or a dead pane) is not
    this seat's proof: nothing is restored."""

    entry = trust_package(tmp_path)
    capture_trust_anchor(database, entry, surface_uuid=FRESH.surface_uuid)
    original_id, _lost_id = relaunched_seat_shape(database, bindings)
    port = FakePort(live={LEAD})
    await restoring_reconciler(
        bindings, port, worker_alive=lambda _session: True
    ).reconcile()
    assert bindings.active_lead("cell-demo") is None
    assert bindings.get(original_id).state == "stale"


@pytest.mark.asyncio
async def test_relaunched_seat_stays_stale_when_its_pane_is_gone(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    entry = trust_package(tmp_path)
    capture_trust_anchor(database, entry)
    original_id, _lost_id = relaunched_seat_shape(database, bindings)
    port = FakePort(live=set())
    await restoring_reconciler(
        bindings, port, worker_alive=lambda _session: True
    ).reconcile()
    assert bindings.active_lead("cell-demo") is None
    assert bindings.get(original_id).state == "stale"


@pytest.mark.asyncio
async def test_restored_seat_registers_at_its_rebooted_workspace(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Sol finding 1: restoration re-mints the binding's workspace, so
    the proven anchor must follow it -- otherwise the trust gate keeps
    comparing against the pre-reboot workspace and the restored seat is
    unregisterable by either route."""

    entry = trust_package(tmp_path)
    capture_trust_anchor(database, entry)
    relaunched_seat_shape(database, bindings)
    port = FakePort(live={REBOOTED_WORKSPACE})
    await restoring_reconciler(
        bindings, port, worker_alive=lambda _session: True
    ).reconcile()

    gate = ChannelTrustGate(
        database,
        EventStore(database),
        ChannelTrustAnchors(database, events=EventStore(database)),
        ControlOperations(database, events=EventStore(database)),
        lambda: DIALOG_TEXT,
        lambda: None,
    )
    verdict = gate.evaluate(
        cell_id="cell-demo",
        session_id=SESSION,
        workspace_uuid=REBOOTED_WORKSPACE.workspace_uuid,
        surface_uuid=REBOOTED_WORKSPACE.surface_uuid,
        profile_alias="max-a",
        entry_path=entry,
        package_root=entry.parents[2],
        launch_argv=list(CHANNEL_ARGV),
        screen_text=DIALOG_TEXT,
    )
    assert verdict.confirmed is True


@pytest.mark.asyncio
async def test_restored_seat_refuses_any_other_workspace(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """The re-mint narrows trust rather than widening it: the pre-reboot
    workspace and any unrelated one are both refused afterwards."""

    entry = trust_package(tmp_path)
    capture_trust_anchor(database, entry)
    relaunched_seat_shape(database, bindings)
    port = FakePort(live={REBOOTED_WORKSPACE})
    await restoring_reconciler(
        bindings, port, worker_alive=lambda _session: True
    ).reconcile()

    gate = ChannelTrustGate(
        database,
        EventStore(database),
        ChannelTrustAnchors(database, events=EventStore(database)),
        ControlOperations(database, events=EventStore(database)),
        lambda: DIALOG_TEXT,
        lambda: None,
    )
    for workspace_uuid in (LEAD.workspace_uuid, FRESH.workspace_uuid):
        verdict = gate.evaluate(
            cell_id="cell-demo",
            session_id=SESSION,
            workspace_uuid=workspace_uuid,
            surface_uuid=REBOOTED_WORKSPACE.surface_uuid,
            profile_alias="max-a",
            entry_path=entry,
            package_root=entry.parents[2],
            launch_argv=list(CHANNEL_ARGV),
            screen_text=DIALOG_TEXT,
        )
        assert verdict.confirmed is False
        assert verdict.first_failure == "workspace_uuid"


@pytest.mark.asyncio
async def test_relaunched_seat_stays_stale_when_its_cell_moved_on(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Sol finding 2: a stale anchored session and its live process can
    outlive the cell that named them. A cell that has rotated to another
    session/profile/lane, or gone inactive, must not have an obsolete
    binding restored as its active owner."""

    drifts = (
        "UPDATE project_cells SET session_id = "
        "'11111111-2222-4222-8222-333333333333' WHERE cell_id = 'cell-demo'",
        "UPDATE project_cells SET profile_alias = 'max-b' "
        "WHERE cell_id = 'cell-demo'",
        "UPDATE project_cells SET lane_role = 'harness' "
        "WHERE cell_id = 'cell-demo'",
        "UPDATE project_cells SET state = 'archived' "
        "WHERE cell_id = 'cell-demo'",
    )
    for index, drift in enumerate(drifts):
        entry = trust_package(tmp_path / str(index))
        capture_trust_anchor(database, entry)
        original_id, _lost_id = relaunched_seat_shape(database, bindings)
        database.execute(drift)
        port = FakePort(live={REBOOTED_WORKSPACE})
        await restoring_reconciler(
            bindings, port, worker_alive=lambda _session: True
        ).reconcile()
        assert bindings.active_lead("cell-demo") is None
        assert bindings.get(original_id).state == "stale"
        assert (
            ChannelTrustAnchors(database, events=EventStore(database))
            .active_for_cell("cell-demo")
            .workspace_uuid
            == LEAD.workspace_uuid
        )
        database.execute("DELETE FROM project_cells")
        database.execute("DELETE FROM cmux_surface_bindings")
        database.execute("DELETE FROM channel_trust_anchors")


def test_restore_lead_refuses_a_racing_owner_or_rotation(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """A change committed between selection and the restore write is
    re-proved under the write lock, so restoration can never produce two
    active owners or an obsolete one -- and the anchor never moves."""

    entry = trust_package(tmp_path)
    capture_trust_anchor(database, entry)
    original_id, _lost_id = relaunched_seat_shape(database, bindings)
    [(selected, anchor_id)] = bindings.restorable_relaunched_leads()
    assert selected.binding_id == original_id
    racing = bind_demo_lead(bindings, FRESH)
    with pytest.raises(CmuxBindingConflict):
        bindings.restore_lead(
            original_id,
            ref=REBOOTED_WORKSPACE,
            reason="relaunched",
            anchor_id=anchor_id,
        )
    bindings.mark_lost(str(racing.binding_id), reason="raced")
    database.execute(
        "UPDATE project_cells SET profile_alias = 'max-b' "
        "WHERE cell_id = 'cell-demo'"
    )
    with pytest.raises(CmuxBindingConflict):
        bindings.restore_lead(
            original_id,
            ref=REBOOTED_WORKSPACE,
            reason="relaunched",
            anchor_id=anchor_id,
        )
    assert bindings.get(original_id).state == "stale"
    anchor = ChannelTrustAnchors(
        database, events=EventStore(database)
    ).active_for_cell("cell-demo")
    assert anchor is not None
    assert anchor.workspace_uuid == LEAD.workspace_uuid


def test_restore_lead_refuses_when_the_selected_anchor_was_replaced(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """The restore must consume the exact anchor selected with the stale seat."""

    entry = trust_package(tmp_path)
    anchors = ChannelTrustAnchors(database, events=EventStore(database))
    selected_anchor = capture_trust_anchor(database, entry)
    original_id, _lost_id = relaunched_seat_shape(database, bindings)
    anchors.rebind(
        cell_id="cell-demo",
        profile_alias="max-a",
        entry_path=entry,
        package_root=entry.parents[2],
        channel_entry="server:hermes-control",
        launch_argv_template=CHANNEL_ARGV,
        workspace_uuid=FRESH.workspace_uuid,
        surface_uuid=FRESH.surface_uuid,
        session_id=SESSION,
    )

    with pytest.raises(CmuxBindingConflict):
        bindings.restore_lead(
            original_id,
            ref=REBOOTED_WORKSPACE,
            reason="relaunched",
            anchor_id=selected_anchor.anchor_id,
        )

    assert bindings.get(original_id).state == "stale"
    active_anchor = anchors.active_for_cell("cell-demo")
    assert active_anchor is not None
    assert active_anchor.anchor_id != selected_anchor.anchor_id
    assert active_anchor.workspace_uuid == FRESH.workspace_uuid


def test_an_anchor_remint_rolls_back_with_its_caller(
    database: Database, tmp_path: Path
) -> None:
    """Sol 7f7fd46f: the restore path has to commit the anchor re-mint
    and the binding write TOGETHER, so the re-mint rides the caller's
    transaction. When that transaction rolls back the anchor must still
    name its original workspace — otherwise a failure after the re-mint
    leaves the anchor moved and the binding stale, which is exactly the
    disagreement this correction exists to prevent."""

    entry = trust_package(tmp_path)
    capture_trust_anchor(database, entry)
    anchors = ChannelTrustAnchors(database, events=EventStore(database))
    before = anchors.active_for_cell("cell-demo")
    assert before is not None

    with (
        pytest.raises(RuntimeError),
        database.transaction() as connection,
    ):
            anchors._rebind_in(
                connection,
                cell_id="cell-demo",
                profile_alias=before.profile_alias,
                entry_path=entry,
                package_root=entry.parents[2],
                channel_entry=before.channel_entry,
                launch_argv_template=before.launch_argv_template,
                workspace_uuid=REBOOTED_WORKSPACE.workspace_uuid,
                surface_uuid=before.surface_uuid,
                session_id=before.session_id,
            )
            raise RuntimeError("the caller's own write failed")

    after = anchors.active_for_cell("cell-demo")
    assert after is not None
    assert after.anchor_id == before.anchor_id
    assert after.workspace_uuid == before.workspace_uuid


# ---------------------------------------------------------------------------
# INFRA-233: bounded per-tick sweep of RETIRED residual lead surfaces.
# ---------------------------------------------------------------------------


def _residual_sweep(
    database: Database,
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    *,
    max_per_tick: int = 3,
) -> CmuxResidualSweep:
    return CmuxResidualSweep(
        bindings=bindings, port=port, database=database, max_per_tick=max_per_tick
    )


def _seed_rotated_residual(
    bindings: CmuxSurfaceBindings,
    *,
    cell_id: str = "cell-demo",
    residual_ref: CmuxSurfaceRef = LEAD,
    active_ref: CmuxSurfaceRef = FRESH,
    session_id: str = SESSION,
    active_session_id: str = SESSION_2,
) -> tuple[object, object]:
    """A cell whose old workspace close was never confirmed, and whose
    seat has since rotated to a genuinely different active binding --
    the exact live defect: the retired surface has no active occupant
    of its own and nothing will ever ``ensure()`` it again."""

    residual = bindings.record_residual(
        project_key="demo",
        cell_id=cell_id,
        session_id=session_id,
        profile_alias="max-a",
        ref=residual_ref,
        reason="session_rotated_close_uncertain",
    )
    active = bindings.bind_lead(
        project_key="demo",
        cell_id=cell_id,
        session_id=active_session_id,
        profile_alias="max-a",
        ref=active_ref,
    )
    return residual, active


def _mark_takeover_retired(bindings: CmuxSurfaceBindings, binding_id: str) -> None:
    """Give a residual the ``takeover_close_pending`` history
    ``swap_within`` writes, so the sweep treats it as takeover-retired."""

    bindings.record_residual_reclaim_attempt(
        binding_id, reason="takeover_close_pending"
    )


@pytest.mark.asyncio
async def test_residual_sweep_closes_a_retired_seat_after_rotation(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    residual, active = _seed_rotated_residual(bindings)
    port = FakePort(live={LEAD, FRESH})

    report = await _residual_sweep(database, bindings, port).tick()

    assert report.closed == (residual.binding_id,)
    assert report.still_residual == ()
    assert port.closed == [LEAD.workspace_uuid]
    assert bindings.get(residual.binding_id).state == "closed"
    # The new active seat is never touched: still active, and its
    # workspace was never asked to close.
    live = bindings.active_lead("cell-demo")
    assert live is not None
    assert live.binding_id == active.binding_id
    assert live.state == "active"
    assert FRESH in port.live
    assert LEAD not in port.live


@pytest.mark.asyncio
async def test_residual_sweep_holds_a_staged_draft_pending_instead_of_closing(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-281 correction (packet 3): this sweep closes a retired
    residual workspace directly, WITHOUT going through
    ``CmuxLeadSeater.close_retired`` at all -- so a takeover-retired
    incumbent's still-staged draft must be respected here too, or a
    ``close_retired`` call that correctly held its close pending would
    still lose the draft the next time this sweep ticks over the same
    row."""

    residual, active = _seed_rotated_residual(bindings)
    _mark_takeover_retired(bindings, residual.binding_id)
    port = FakePort(live={LEAD, FRESH}, screen="❯ unsent operator note\n")  # noqa: RUF001

    report = await _residual_sweep(database, bindings, port).tick()

    assert report.closed == ()
    assert report.still_residual == ((residual.binding_id, "takeover_draft_pending"),)
    assert port.closed == []
    assert bindings.get(residual.binding_id).state == "residual"
    live = bindings.active_lead("cell-demo")
    assert live is not None
    assert live.binding_id == active.binding_id


@pytest.mark.asyncio
async def test_residual_sweep_draft_hold_is_idempotent_and_never_starves_reclaims(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Correction eebec598: a draft-held pane is not a close attempt. It
    never counts toward ``max_per_tick`` -- so a long-held draft cannot
    starve the other residual reclaims behind it -- and a hold whose
    reason is already the binding's latest reason is not re-journaled
    on every tick."""

    held, _held_active = _seed_rotated_residual(
        bindings,
        cell_id="cell-r1",
        residual_ref=LEAD,
        active_ref=FRESH,
        session_id=SESSION,
        active_session_id=SESSION_2,
    )
    _mark_takeover_retired(bindings, held.binding_id)
    second, _second_active = _seed_rotated_residual(
        bindings,
        cell_id="cell-r2",
        residual_ref=HARNESS,
        active_ref=THIRD,
        session_id=HARNESS_SESSION,
        active_session_id=SESSION_2,
    )
    third, _third_active = _seed_rotated_residual(
        bindings,
        cell_id="cell-r3",
        residual_ref=NEWPROJ,
        active_ref=ORCH,
        session_id=NEW_PROJECT_SESSION,
        active_session_id=SESSION_2,
    )

    class DraftOnOnePanePort(FakePort):
        async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
            self.screen_reads += 1
            if ref.workspace_uuid == LEAD.workspace_uuid:
                return "❯ unsent operator note\n"  # noqa: RUF001
            return ""

    port = DraftOnOnePanePort(live={LEAD, FRESH, HARNESS, THIRD, NEWPROJ, ORCH})
    sweep = _residual_sweep(database, bindings, port, max_per_tick=2)

    def hold_receipts() -> int:
        return int(
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE aggregate_type = 'cmux_binding' "
                "AND aggregate_id = ? "
                "AND json_extract(payload_json, '$.reason') = ?",
                (held.binding_id, "takeover_draft_pending"),
            )
            or 0
        )

    first = await sweep.tick()

    # Both other residuals were closed within max_per_tick=2: the held
    # pane took no slot.
    assert first.closed == (second.binding_id, third.binding_id)
    assert first.still_residual == ((held.binding_id, "takeover_draft_pending"),)
    assert LEAD.workspace_uuid not in port.closed
    assert hold_receipts() == 1

    again = await sweep.tick()

    assert again.closed == ()
    assert again.still_residual == ((held.binding_id, "takeover_draft_pending"),)
    assert bindings.get(held.binding_id).state == "residual"
    # Idempotent: the unchanged hold wrote no second receipt.
    assert hold_receipts() == 1


@pytest.mark.asyncio
async def test_residual_sweep_never_draft_checks_a_non_takeover_residual(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Correction eebec598 follow-up: the draft hold applies ONLY to
    takeover-retired bindings. An ordinary retired residual lead (no
    ``takeover_close_pending`` in its history) keeps its pre-INFRA-281
    sweep close exactly -- an unreadable screen, or even a visible
    draft, never holds it."""

    residual, _active = _seed_rotated_residual(bindings)
    port = FakePort(
        live={LEAD, FRESH},
        screen="❯ unsent operator note\n",  # noqa: RUF001
        fail={"read_screen": CmuxUnavailable("cmux command timed out")},
    )

    report = await _residual_sweep(database, bindings, port).tick()

    assert report.closed == (residual.binding_id,)
    assert report.still_residual == ()
    assert port.closed == [LEAD.workspace_uuid]
    assert bindings.get(residual.binding_id).state == "closed"
    # Not even consulted: the screen is never read for it.
    assert port.screen_reads == 0


@pytest.mark.asyncio
async def test_residual_sweep_holds_a_live_takeover_pane_whose_read_fails(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """An ambiguous read failure on a takeover residual whose workspace
    cmux still lists fails closed as ``takeover_draft_unverified``."""

    residual, _active = _seed_rotated_residual(bindings)
    _mark_takeover_retired(bindings, residual.binding_id)
    port = FakePort(
        live={LEAD, FRESH},
        fail={"read_screen": CmuxUnavailable("cmux command timed out")},
    )

    report = await _residual_sweep(database, bindings, port).tick()

    assert report.closed == ()
    assert report.still_residual == (
        (residual.binding_id, "takeover_draft_unverified"),
    )
    assert port.closed == []
    assert bindings.get(residual.binding_id).state == "residual"


@pytest.mark.asyncio
async def test_residual_sweep_holds_when_the_live_listing_also_fails(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A read failure is only proof of a gone pane when cmux positively
    lists its workspaces; a failing listing is ambiguous and holds."""

    residual, _active = _seed_rotated_residual(bindings)
    _mark_takeover_retired(bindings, residual.binding_id)
    port = FakePort(
        live={FRESH},
        fail={
            "read_screen": CmuxUnavailable("cmux command timed out"),
            "live_workspace_uuids": CmuxUnavailable("cmux command timed out"),
        },
    )

    report = await _residual_sweep(database, bindings, port).tick()

    assert report.closed == ()
    assert report.still_residual == (
        (residual.binding_id, "takeover_draft_unverified"),
    )
    assert port.closed == []


@pytest.mark.asyncio
async def test_residual_sweep_closes_a_takeover_residual_whose_workspace_is_gone(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Correction eebec598 follow-up: a read failure on a takeover
    residual whose workspace cmux no longer lists is NOT a hold -- there
    is no pane, so no draft can be lost -- and the reclaim proceeds."""

    residual, _active = _seed_rotated_residual(bindings)
    _mark_takeover_retired(bindings, residual.binding_id)
    port = FakePort(
        live={FRESH},
        fail={"read_screen": CmuxUnavailable("no such surface")},
    )

    report = await _residual_sweep(database, bindings, port).tick()

    assert report.closed == (residual.binding_id,)
    assert report.still_residual == ()
    assert port.closed == [LEAD.workspace_uuid]
    assert bindings.get(residual.binding_id).state == "closed"
    assert bindings.latest_reason(residual.binding_id) != "takeover_draft_unverified"


@pytest.mark.asyncio
async def test_residual_sweep_keeps_the_binding_residual_when_close_keeps_failing(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    residual, _active = _seed_rotated_residual(bindings)
    port = FakePort(
        live={LEAD, FRESH},
        fail={"close_workspace": CmuxUnavailable("cmux command timed out")},
    )

    report = await _residual_sweep(database, bindings, port).tick()

    assert report.closed == ()
    assert report.still_residual == (
        (residual.binding_id, "retired_surface_close_failed:1"),
    )
    held = bindings.get(residual.binding_id)
    assert held.state == "residual"
    # The tick returned normally; the failure never propagated.
    assert port.closed == []

    # A second failing tick advances the durable failure counter rather
    # than repeating the first attempt's reason.
    second_report = await _residual_sweep(database, bindings, port).tick()
    assert second_report.still_residual == (
        (residual.binding_id, "retired_surface_close_failed:2"),
    )


@pytest.mark.asyncio
async def test_residual_sweep_bounds_work_to_max_per_tick(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    first_residual, _first_active = _seed_rotated_residual(
        bindings,
        cell_id="cell-r1",
        residual_ref=LEAD,
        active_ref=FRESH,
        session_id=SESSION,
        active_session_id=SESSION_2,
    )
    second_residual, _second_active = _seed_rotated_residual(
        bindings,
        cell_id="cell-r2",
        residual_ref=HARNESS,
        active_ref=THIRD,
        session_id=HARNESS_SESSION,
        active_session_id=SESSION_2,
    )
    third_residual, _third_active = _seed_rotated_residual(
        bindings,
        cell_id="cell-r3",
        residual_ref=NEWPROJ,
        active_ref=ORCH,
        session_id=NEW_PROJECT_SESSION,
        active_session_id=SESSION_2,
    )
    port = FakePort(live={LEAD, FRESH, HARNESS, THIRD, NEWPROJ, ORCH})

    report = await _residual_sweep(database, bindings, port, max_per_tick=2).tick()

    assert len(report.closed) == 2
    assert report.closed == (first_residual.binding_id, second_residual.binding_id)
    # The third candidate was never even attempted this tick.
    assert bindings.get(third_residual.binding_id).state == "residual"
    assert third_residual.workspace_uuid not in port.closed


@pytest.mark.asyncio
async def test_residual_sweep_leaves_a_cells_only_current_seat_untouched(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A residual binding with no active sibling, whose cell is still
    live, may be an in-flight write-ahead activation the seater's own
    ``ensure()`` will resolve -- the sweep must never race it."""

    seed_cell(database)
    residual = bindings.record_residual(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=LEAD,
        reason="activation_pending",
    )
    port = FakePort(live={LEAD})

    report = await _residual_sweep(database, bindings, port).tick()

    assert report == ResidualSweepReport()
    assert bindings.get(residual.binding_id).state == "residual"
    assert port.closed == []


@pytest.mark.asyncio
async def test_residual_sweep_retires_a_residual_whose_cell_is_gone(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """No active sibling AND no live project cell: the cell was retired
    entirely and nothing will ever seat it again."""

    residual = bindings.record_residual(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=LEAD,
        reason="dead_worker_surface_missing_close_uncertain",
    )
    port = FakePort(live={LEAD})

    report = await _residual_sweep(database, bindings, port).tick()

    assert report.closed == (residual.binding_id,)
    assert bindings.get(residual.binding_id).state == "closed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cell_state", ["starting", "active", "handoff_required", "paused"]
)
async def test_residual_sweep_never_closes_the_sole_seat_of_a_live_cell(
    database: Database, bindings: CmuxSurfaceBindings, cell_state: str
) -> None:
    """Sol correction 39bb7195 (INFRA-233): every state the cell service
    counts as occupancy protects a sole residual seat -- a starting cell's
    write-ahead activation, a paused lead, or one mid-handoff still owns
    its workspace. Only a distinct active sibling or a cell that has left
    every live state makes the residual seat retired."""

    seed_cell(database, state=cell_state)
    residual = bindings.record_residual(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=LEAD,
        reason="activation_pending",
    )
    port = FakePort(live={LEAD})

    report = await _residual_sweep(database, bindings, port).tick()

    assert report == ResidualSweepReport()
    assert bindings.get(residual.binding_id).state == "residual"
    assert port.closed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cell_state", ["retired", "failed"])
async def test_residual_sweep_retires_the_seat_of_a_terminal_cell(
    database: Database, bindings: CmuxSurfaceBindings, cell_state: str
) -> None:
    """A cell that has left every live state (like an absent cell) has
    genuinely retired its sole residual workspace."""

    seed_cell(database, state=cell_state)
    residual = bindings.record_residual(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=LEAD,
        reason="dead_worker_surface_missing_close_uncertain",
    )
    port = FakePort(live={LEAD})

    report = await _residual_sweep(database, bindings, port).tick()

    assert report.closed == (residual.binding_id,)
    assert bindings.get(residual.binding_id).state == "closed"


def test_residual_sweep_live_states_match_the_cell_service_vocabulary() -> None:
    """The sweep restates the live-state tuple (cells.py imports this
    module, so it cannot import it); pin the two equal so a new live
    state can never silently make its sole seat sweepable."""

    from hermes_orchestrator import cells as cells_module
    from hermes_orchestrator import cmux_surfaces as surfaces_module

    assert tuple(surfaces_module._LIVE_CELL_STATES) == tuple(
        cells_module._ACTIVE_CELL_STATES
    )


def test_retired_surfaces_lists_residual_and_stale_lead_bindings(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    residual, active = _seed_rotated_residual(bindings)

    active_binding = bindings.get(active.binding_id)
    # ``replace`` returns the NEW successor generation (active); the
    # PREDECESSOR retires to 'stale' at its own original binding_id.
    new_active = bindings.replace(
        active_binding.binding_id, THIRD, reason="test_stale_transition"
    )
    predecessor = bindings.get(active_binding.binding_id)
    assert predecessor.state == "stale"

    rows = {row.binding_id: row for row in bindings.retired_surfaces()}

    assert residual.binding_id in rows
    residual_row = rows[residual.binding_id]
    assert residual_row.state == "residual"
    assert residual_row.cell_id == "cell-demo"
    assert residual_row.project_key == "demo"
    assert residual_row.workspace_uuid == LEAD.workspace_uuid
    assert residual_row.reason == "session_rotated_close_uncertain"
    assert residual_row.updated_at == residual.updated_at

    assert predecessor.binding_id in rows
    stale_row = rows[predecessor.binding_id]
    assert stale_row.state == "stale"
    assert stale_row.reason == "test_stale_transition"

    # The new active generation is neither residual nor stale.
    assert new_active.binding_id not in rows


# ---------------------------------------------------------------------------
# INFRA-295: preflighted managed resume composition.
#
# ``compose_managed_resume_command`` is the ONE composer every managed
# launch/rotation path runs, validated against the shared structural
# bound (``cmux.RESPAWN_COMMAND_MAX_LENGTH``) BEFORE any replacement
# state is allocated. ``CmuxLeadSeater.preflight_resume_command`` lets a
# rotation compose -- and validate -- the EXACT command a real launch
# would store, without writing anything: no workspace, no intent, no
# binding, no channel config on disk.
# ---------------------------------------------------------------------------


class FakeChannelLaunchWithConfigPath(FakeChannelLaunch):
    """A channel launch source whose ``config_path_for`` returns the
    exact deterministic path ``generate`` would write (INFRA-295) --
    lets a preflight compose the exact channel extension a real launch
    would carry without writing anything to disk."""

    def config_path_for(self, session_id: str) -> Path:
        assert self.config is not None
        return self.config


def _deep_prefix(total_length: int) -> str:
    """An absolute, multi-segment directory prefix of exactly
    ``total_length`` characters -- repeated ``/segment`` components
    plus one padded final component, a realistic deep checkout tree
    shape, never one padded blob."""

    assert total_length >= 2
    parts: list[str] = []
    remaining = total_length
    while remaining > 16:
        parts.append("segment")
        remaining -= len("/segment")
    prefix = "/" + "/".join(parts)
    pad_needed = total_length - len(prefix)
    assert pad_needed >= 1
    prefix += "/" + ("x" * (pad_needed - 1))
    assert len(prefix) == total_length
    return prefix


def _instructions_path(total_length: int, *, content_hash: str = "a" * 64) -> Path:
    """A materialized role-package instructions path of exactly
    ``total_length`` characters -- a deep multi-segment prefix before
    the fixed ``packages/<64-hex>/instructions.md`` suffix
    ``classic_resume_command`` requires."""

    suffix = f"/packages/{content_hash}/instructions.md"
    path = Path(_deep_prefix(total_length - len(suffix)) + suffix)
    assert len(str(path)) == total_length
    return path


def _channel_config_path(total_length: int, *, session_id: str) -> Path:
    """A controller-generated session-scoped channel config path of
    exactly ``total_length`` characters, named by ``session_id`` as
    ``classic_channel_command`` requires."""

    suffix = f"/{session_id}.mcp.json"
    path = Path(_deep_prefix(total_length - len(suffix)) + suffix)
    assert len(str(path)) == total_length
    return path


class TestManagedResumeComposition:
    """``compose_managed_resume_command`` and the write-ordering
    ``_activate_lead_seat`` composes and validates before allocating
    any replacement state."""

    def test_composes_the_exact_553_character_live_command(self) -> None:
        """The exact shape the Harness composes live: the managed env
        prefix ahead of the ``--resume`` form of a channel-launched
        classic command carrying a materialized package and model."""

        from hermes_orchestrator.cmux_surfaces import (
            classic_channel_command,
            compose_managed_resume_command,
        )

        content_hash = "a" * 64
        prompt = Path(
            "/Users/josystem/.local/share/hermes-orchestrator/packages/"
            f"{content_hash}/instructions.md"
        )
        config = Path(
            "/Users/josystem/.local/share/hermes-orchestrator/channels/"
            f"{SESSION}.mcp.json"
        )
        command = classic_channel_command(
            SESSION,
            resume=False,
            channel_config=config,
            prompt_file=prompt,
            model="fable",
        )
        env = {
            "CLAUDE_CONFIG_DIR": "/profiles/max-a",
            "CMUX_CLAUDE_HOOKS_DISABLED": "1",
            "CMUX_CLAUDE_HOOK_CMUX_BIN": (
                "/Applications/cmux.app/Contents/Resources/bin/cmux"
            ),
        }

        resumed = compose_managed_resume_command(command, SESSION, env)

        assert resumed == (
            "env CMUX_CLAUDE_HOOKS_DISABLED=1 "
            "CMUX_CLAUDE_HOOK_CMUX_BIN="
            "/Applications/cmux.app/Contents/Resources/bin/cmux "
            f"claude --resume {SESSION} {SKIP_PERMISSIONS_FLAG} "
            f"--model fable --append-system-prompt-file {prompt} "
            f"--mcp-config {config} "
            f"--dangerously-load-development-channels {CHANNEL_ENTRY}"
        )
        # INFRA-394: measured at 553 characters while the channel
        # presented as ``server:hermes-control``; the Harness spelling
        # is exactly one character longer, derived rather than re-pinned.
        assert len(resumed) == 553 + (len(CHANNEL_ENTRY) - len(LEGACY_CHANNEL_ENTRY))
        # It validates against the shared structural bound -- a
        # refusal here would have raised before this line.
        from hermes_orchestrator.cmux import validate_respawn_command

        assert validate_respawn_command(resumed) == resumed

    def test_falls_back_to_the_plain_command_when_the_env_has_no_safe_cmux_bin(
        self,
    ) -> None:
        """No safely-expressible ``CMUX_CLAUDE_HOOK_CMUX_BIN`` -- the
        composed command carries no env prefix at all, exactly the
        plain ``--resume`` form."""

        from hermes_orchestrator.cmux_surfaces import (
            classic_resume_command,
            compose_managed_resume_command,
        )

        env = {
            "CLAUDE_CONFIG_DIR": "/profiles/max-a",
            "CMUX_CLAUDE_HOOKS_DISABLED": "1",
        }
        command = f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"

        resumed = compose_managed_resume_command(command, SESSION, env)

        assert resumed == classic_resume_command(SESSION, resume=True)
        assert not resumed.startswith("env ")

    @pytest.mark.asyncio
    async def test_activate_lead_seat_refuses_before_any_replacement_state_exists(
        self,
        monkeypatch: pytest.MonkeyPatch,
        database: Database,
        bindings: CmuxSurfaceBindings,
    ) -> None:
        """INFRA-295: ``_activate_lead_seat`` composes and validates the
        stored resume command BEFORE ``bindings.record_intent`` or
        ``port.create_workspace`` -- a refusal here must leave no
        replacement state allocated at all: no intent row, no binding
        row, no ``managed_launches`` row, and the port never called."""

        import hermes_orchestrator.cmux_surfaces as cmux_surfaces_module
        from hermes_orchestrator.cmux import RespawnCommandRefused
        from hermes_orchestrator.cmux_surfaces import _activate_lead_seat

        def _always_refuse(command: str, *, what: str = "a respawn command") -> str:
            raise RespawnCommandRefused(f"{what} refused for this test")

        monkeypatch.setattr(
            cmux_surfaces_module, "validate_respawn_command", _always_refuse
        )
        port = FakePort(next_refs=[LEAD])

        with pytest.raises(RespawnCommandRefused):
            await _activate_lead_seat(
                port,
                bindings,
                project_key="demo",
                cwd=Path("/repos/demo"),
                config_dir=Path("/profiles/max-a"),
                cell_id="cell-demo",
                session_id=SESSION,
                profile_alias="max-a",
            )

        assert port.created == []
        assert port.resumes == []
        assert bindings.pending_intents_for_cell("cell-demo") == ()
        assert bindings.active_lead("cell-demo") is None
        assert (
            database.execute(
                "SELECT COUNT(*) FROM cmux_activation_intents"
            ).fetchone()[0]
            == 0
        )
        assert (
            database.execute(
                "SELECT COUNT(*) FROM cmux_surface_bindings"
            ).fetchone()[0]
            == 0
        )
        assert (
            database.execute("SELECT COUNT(*) FROM managed_launches").fetchone()[0]
            == 0
        )


def _package_preview(
    instructions_path: Path,
    model: str,
    *,
    content_hash: str = "a" * 64,
    role: str = "implementer",
    runtime: str = "claude-code",
) -> object:
    """A ``LaunchPackagePreview`` for a fake ``replacement_packages``
    collaborator (INFRA-302): ``ReplacementPackagePreview`` returns the
    real preview object -- not a bare ``(path, model)`` tuple -- so a
    staged takeover's drift check has a ``content_hash`` to compare
    against, exactly like the real ``LaunchPackageMaterializer.preview``
    a wired production resolver returns."""

    from hermes_orchestrator.launch_packages import LaunchPackagePreview

    return LaunchPackagePreview(
        content_hash=content_hash,
        role=role,
        runtime=runtime,
        model=model,
        instructions_path=instructions_path,
    )


class TestReplacementResumePreflight:
    """``CmuxLeadSeater.preflight_resume_command`` (INFRA-295): compose
    -- and validate -- the exact managed resume command a real
    ``ensure`` launch would store for a prospective REPLACEMENT
    session, without allocating or writing anything."""

    @pytest.mark.asyncio
    async def test_preflight_matches_what_ensure_later_stores(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        from hermes_orchestrator.cmux_surfaces import CmuxLeadSeater

        channel_config = Path(f"/state/channels/{SESSION}.mcp.json")
        channel_launch = FakeChannelLaunchWithConfigPath(config=channel_config)
        port = FakePort(next_refs=[LEAD])
        lead_seater = CmuxLeadSeater(
            bindings=bindings,
            port=port,
            project_paths={"demo": Path("/repos/demo")},
            profile_dirs=FakeProfileDirs({"max-a": Path("/profiles/max-a")}),
            channel_launch=channel_launch,
            cmux_cli="/opt/cmux/bin/cmux",
        )
        classic_command = f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"

        preflighted = lead_seater.preflight_resume_command(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-a",
            classic_command=classic_command,
        )
        await lead_seater.ensure(
            **demo_seat(), classic_command=classic_command
        )

        [(ref, stored)] = port.resumes
        assert ref == LEAD
        assert preflighted == stored

    def test_preflight_writes_nothing(
        self, database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
    ) -> None:
        packages_root = tmp_path / "packages"
        channels_dir = tmp_path / "channels"
        channel_config = channels_dir / f"{SESSION}.mcp.json"
        channel_launch = FakeChannelLaunchWithConfigPath(config=channel_config)
        port = FakePort(next_refs=[LEAD])

        def replacement_packages(project_key: str, cell_id: str):
            return _package_preview(
                packages_root / ("a" * 64) / "instructions.md", "fable"
            )

        from hermes_orchestrator.cmux_surfaces import CmuxLeadSeater

        lead_seater = CmuxLeadSeater(
            bindings=bindings,
            port=port,
            project_paths={"demo": Path("/repos/demo")},
            profile_dirs=FakeProfileDirs({"max-a": Path("/profiles/max-a")}),
            channel_launch=channel_launch,
            replacement_packages=replacement_packages,
        )

        lead_seater.preflight_resume_command(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-a",
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert channel_launch.generated == []
        assert not packages_root.exists()
        assert not channels_dir.exists()
        assert port.created == []
        assert port.resumes == []
        assert bindings.pending_intents_for_cell("cell-demo") == ()
        assert bindings.active_lead("cell-demo") is None
        assert (
            database.execute(
                "SELECT COUNT(*) FROM cmux_activation_intents"
            ).fetchone()[0]
            == 0
        )
        assert (
            database.execute(
                "SELECT COUNT(*) FROM cmux_surface_bindings"
            ).fetchone()[0]
            == 0
        )

    def test_preflight_carries_the_replacement_package_not_the_incumbent(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """``_seat_command_parts``'s ``launch_packages``/
        ``worker_generations`` resolve the CELL'S CURRENT (incumbent)
        binding -- the seat being rotated away. A preflight must carry
        the REPLACEMENT generation's package instead, never the
        incumbent's."""

        from hermes_orchestrator.cmux_surfaces import CmuxLeadSeater
        from hermes_orchestrator.launch_packages import LaunchPackage

        incumbent_path = Path(f"/state/packages/{'a' * 64}/instructions.md")
        replacement_path = Path(f"/state/packages/{'b' * 64}/instructions.md")

        def launch_packages(seat_id: str, generation: int) -> LaunchPackage:
            return LaunchPackage(
                content_hash="a" * 64,
                role="implementer",
                runtime="claude",
                model="incumbent-model",
                capabilities=(),
                instructions_path=incumbent_path,
                required_skills=(),
                optional_skills=(),
                goal="incumbent goal",
            )

        def replacement_packages(project_key: str, cell_id: str):
            return _package_preview(
                replacement_path, "replacement-model", content_hash="b" * 64
            )

        port = FakePort(next_refs=[LEAD])
        lead_seater = CmuxLeadSeater(
            bindings=bindings,
            port=port,
            project_paths={"demo": Path("/repos/demo")},
            profile_dirs=FakeProfileDirs({"max-a": Path("/profiles/max-a")}),
            launch_packages=launch_packages,
            worker_generations=lambda cell_id: 1,
            replacement_packages=replacement_packages,
        )

        preflighted = lead_seater.preflight_resume_command(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-a",
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

        assert str(replacement_path) in preflighted
        assert "replacement-model" in preflighted
        assert str(incumbent_path) not in preflighted
        assert "incumbent-model" not in preflighted

    def test_preflight_refuses_an_oversized_replacement_model(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        from hermes_orchestrator.cmux import MODEL_VALUE_MAX_LENGTH
        from hermes_orchestrator.cmux_surfaces import (
            CmuxBindingConflict,
            CmuxLeadSeater,
        )

        oversized_model = "m" * (MODEL_VALUE_MAX_LENGTH + 1)

        def replacement_packages(project_key: str, cell_id: str):
            return _package_preview(
                Path(f"/state/packages/{'a' * 64}/instructions.md"),
                oversized_model,
            )

        port = FakePort(next_refs=[LEAD])
        lead_seater = CmuxLeadSeater(
            bindings=bindings,
            port=port,
            project_paths={"demo": Path("/repos/demo")},
            profile_dirs=FakeProfileDirs({"max-a": Path("/profiles/max-a")}),
            replacement_packages=replacement_packages,
        )

        with pytest.raises(CmuxBindingConflict):
            lead_seater.preflight_resume_command(
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                profile_alias="max-a",
                classic_command=(
                    f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
                ),
            )

        assert port.created == []
        assert port.resumes == []
        assert bindings.active_lead("cell-demo") is None
        assert (
            database.execute(
                "SELECT COUNT(*) FROM cmux_activation_intents"
            ).fetchone()[0]
            == 0
        )

    def test_preflight_refuses_an_oversized_replacement_instructions_path(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        from hermes_orchestrator.cmux import MAX_COMMAND_PATH_LENGTH
        from hermes_orchestrator.cmux_surfaces import (
            CmuxBindingConflict,
            CmuxLeadSeater,
        )

        oversized_path = _instructions_path(MAX_COMMAND_PATH_LENGTH + 1)

        def replacement_packages(project_key: str, cell_id: str):
            return _package_preview(oversized_path, "fable")

        port = FakePort(next_refs=[LEAD])
        lead_seater = CmuxLeadSeater(
            bindings=bindings,
            port=port,
            project_paths={"demo": Path("/repos/demo")},
            profile_dirs=FakeProfileDirs({"max-a": Path("/profiles/max-a")}),
            replacement_packages=replacement_packages,
        )

        with pytest.raises(CmuxBindingConflict):
            lead_seater.preflight_resume_command(
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                profile_alias="max-a",
                classic_command=(
                    f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}"
                ),
            )

        assert port.created == []
        assert port.resumes == []
        assert bindings.active_lead("cell-demo") is None
        assert (
            database.execute(
                "SELECT COUNT(*) FROM cmux_activation_intents"
            ).fetchone()[0]
            == 0
        )


class TestCommandPathLengthBounds:
    """``classic_resume_command``/``classic_channel_command`` admit a
    realistic deep path within ``MAX_COMMAND_PATH_LENGTH`` and refuse
    one over the bound or one carrying a newline -- symbolic against
    the shared constants (INFRA-295: ``MAX_COMMAND_PATH_LENGTH`` is
    macOS's ``PATH_MAX``, not a smaller fixed literal)."""

    def test_classic_resume_command_admits_a_deep_multi_segment_prompt_path(
        self,
    ) -> None:
        from hermes_orchestrator.cmux import RESPAWN_COMMAND_MAX_LENGTH
        from hermes_orchestrator.cmux_surfaces import (
            classic_resume_command,
            compose_managed_resume_command,
        )

        prompt = _instructions_path(320)

        command = classic_resume_command(
            SESSION, resume=True, prompt_file=prompt, model="fable"
        )
        resumed = compose_managed_resume_command(
            command, SESSION, {"CMUX_CLAUDE_HOOKS_DISABLED": "1"}
        )

        assert str(prompt) in resumed
        assert len(resumed) <= RESPAWN_COMMAND_MAX_LENGTH

    def test_classic_resume_command_refuses_a_prompt_path_over_the_bound(
        self,
    ) -> None:
        from hermes_orchestrator.cmux import MAX_COMMAND_PATH_LENGTH
        from hermes_orchestrator.cmux_surfaces import (
            CmuxBindingConflict,
            classic_resume_command,
        )

        oversized = _instructions_path(MAX_COMMAND_PATH_LENGTH + 1)

        with pytest.raises(CmuxBindingConflict):
            classic_resume_command(SESSION, resume=True, prompt_file=oversized)

    def test_classic_resume_command_refuses_a_prompt_path_with_a_newline(
        self,
    ) -> None:
        from hermes_orchestrator.cmux_surfaces import (
            CmuxBindingConflict,
            classic_resume_command,
        )

        tampered = Path(f"/state/packages/{'a' * 64}/instructions.md\n")

        with pytest.raises(CmuxBindingConflict):
            classic_resume_command(SESSION, resume=True, prompt_file=tampered)

    def test_classic_channel_command_admits_a_deep_multi_segment_config_path(
        self,
    ) -> None:
        from hermes_orchestrator.cmux import RESPAWN_COMMAND_MAX_LENGTH
        from hermes_orchestrator.cmux_surfaces import (
            classic_channel_command,
            compose_managed_resume_command,
        )

        config = _channel_config_path(320, session_id=SESSION)

        command = classic_channel_command(SESSION, resume=True, channel_config=config)
        resumed = compose_managed_resume_command(
            command, SESSION, {"CMUX_CLAUDE_HOOKS_DISABLED": "1"}
        )

        assert str(config) in resumed
        assert len(resumed) <= RESPAWN_COMMAND_MAX_LENGTH

    def test_classic_channel_command_refuses_a_config_path_over_the_bound(
        self,
    ) -> None:
        from hermes_orchestrator.cmux import MAX_COMMAND_PATH_LENGTH

        oversized = _channel_config_path(
            MAX_COMMAND_PATH_LENGTH + 1, session_id=SESSION
        )

        with pytest.raises(CmuxBindingConflict):
            classic_channel_command(SESSION, resume=True, channel_config=oversized)

    def test_classic_channel_command_refuses_a_config_path_with_a_newline(
        self,
    ) -> None:
        tampered = Path(f"/state/channels/{SESSION}.mcp.json\n")

        with pytest.raises(CmuxBindingConflict):
            classic_channel_command(SESSION, resume=True, channel_config=tampered)

    def test_classic_channel_command_strict_default_off_is_unchanged(
        self,
    ) -> None:
        """INFRA-556 Token S4: omitting ``strict`` (every existing
        caller) composes byte-identically to before the flag existed."""

        config = Path(f"/state/channels/{SESSION}.mcp.json")

        command = classic_channel_command(SESSION, resume=True, channel_config=config)

        assert "--strict-mcp-config" not in command
        assert (
            f"--mcp-config {config} "
            "--dangerously-load-development-channels server:harness-control"
        ) in command

    def test_classic_channel_command_strict_on_adds_the_flag_after_mcp_config(
        self,
    ) -> None:
        config = Path(f"/state/channels/{SESSION}.mcp.json")

        command = classic_channel_command(
            SESSION, resume=True, channel_config=config, strict=True
        )

        assert (
            f"--mcp-config {config} --strict-mcp-config "
            "--dangerously-load-development-channels server:harness-control"
        ) in command
        assert _CLASSIC_COMMAND.fullmatch(command) is not None

    def test_classic_channel_command_strict_on_still_admits_the_bound_length(
        self,
    ) -> None:
        from hermes_orchestrator.cmux import RESPAWN_COMMAND_MAX_LENGTH
        from hermes_orchestrator.cmux_surfaces import compose_managed_resume_command

        config = _channel_config_path(320, session_id=SESSION)

        command = classic_channel_command(
            SESSION, resume=True, channel_config=config, strict=True
        )
        resumed = compose_managed_resume_command(
            command, SESSION, {"CMUX_CLAUDE_HOOKS_DISABLED": "1"}
        )

        assert "--strict-mcp-config" in resumed
        assert len(resumed) <= RESPAWN_COMMAND_MAX_LENGTH


# --------------------------------------------------------------------
# INFRA-263 (reopened): a managed rotation's replacement can legitimately
# lack the pre-INFRA-291 cmux wrapper's injected ``--settings <hooks
# json>`` pair -- proven ONLY by the seat's own durable ``managed_launches``
# row, never inferred from the argv itself. See ``_managed_hooks_disabled``
# and ``ChannelTrustConfirmer.confirm_seat`` in cmux_surfaces.py, and
# ``argv_template_match``/``is_cmux_wrapper_settings``/``rebind`` in
# channel_trust.py.
# --------------------------------------------------------------------

#: The cmux wrapper's injected hook-settings document: every hook shells
#: out to the cmux binary's own ``hooks`` subcommand and nothing else --
#: the ONE shape ``is_cmux_wrapper_settings`` recognizes as retireable.
_WRAPPER_SETTINGS_JSON = json.dumps(
    {
        "preferredNotifChannel": "notifications_disabled",
        "hooks": {
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": (
                                '"${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}" '
                                "hooks claude stop"
                            ),
                            "timeout": 10,
                        }
                    ],
                }
            ]
        },
    }
)


def _wrapper_launch_argv_template(old_prompt: Path) -> list[str]:
    """The pre-INFRA-291 wrapper-shaped launch template a retiring
    anchor carries: cmux's own injected ``--settings`` pair immediately
    after ``claude``, ahead of the ordinary classic grammar."""

    return [
        "claude",
        "--settings",
        _WRAPPER_SETTINGS_JSON,
        "--session-id",
        SESSION,
        SKIP_PERMISSIONS_FLAG,
        "--append-system-prompt-file",
        str(old_prompt),
        "--mcp-config",
        f"/state/channels/{SESSION}.mcp.json",
        "--dangerously-load-development-channels",
        "server:hermes-control",
    ]


def _managed_replacement_argv(new_prompt: Path) -> list[str]:
    """The INFRA-291 managed replacement's live argv: no wrapper
    ``--settings`` pair, resumed under the new session, extended with
    the new immutable runtime's lead prompt."""

    return [
        "claude",
        "--resume",
        SESSION_2,
        SKIP_PERMISSIONS_FLAG,
        "--append-system-prompt-file",
        str(new_prompt),
        "--mcp-config",
        f"/state/channels/{SESSION_2}.mcp.json",
        "--dangerously-load-development-channels",
        "server:hermes-control",
    ]


@pytest.mark.asyncio
async def test_managed_rotation_with_unchanged_content_carries_trust_without_a_keypress_receipt(  # noqa: E501
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-263 (reopened): the retiring anchor's template is the
    pre-INFRA-291 wrapper shape, whose OLD immutable runtime directory
    no longer exists on disk. The replacement's seat has a durable
    ``managed_launches`` row proving ``CMUX_CLAUDE_HOOKS_DISABLED=1``
    for its exact generation, and its live argv is the managed shape
    (no ``--settings`` pair). ``confirm_seat`` must carry the anchor
    forward -- zero ``channel.rebind_refused``/``channel.
    approval_required`` receipts -- pin the successor to the
    replacement's session/surface with the MANAGED argv as its new
    trusted template, and the gate must auto-confirm with exactly one
    keypress and no operator dialog click."""

    seed_cell(database)
    entry = trust_package(tmp_path)
    old_prompt = tmp_path / "runtimes" / ("a" * 40) / "prompts" / "claude-lead.md"
    new_prompt = tmp_path / "runtimes" / ("b" * 40) / "prompts" / "claude-lead.md"
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")

    anchors = ChannelTrustAnchors(database, events=EventStore(database))
    predecessor = anchors.capture(
        cell_id="cell-demo",
        profile_alias="max-a",
        entry_path=entry,
        package_root=entry.parents[2],
        channel_entry="server:hermes-control",
        launch_argv_template=_wrapper_launch_argv_template(old_prompt),
        workspace_uuid=LEAD.workspace_uuid,
        surface_uuid=LEAD.surface_uuid,
        session_id=SESSION,
        prompt_pattern=APPROVED_PROMPT_PATTERN,
    )
    binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        ref=FRESH,
    )

    from hermes_orchestrator.managed_launches import record_managed_launch

    record_managed_launch(
        database,
        cell_id="cell-demo",
        session_id=SESSION_2,
        generation=binding.generation,
        settings_sha256="a" * 64,
        env={
            "CMUX_CLAUDE_HOOKS_DISABLED": "1",
            "CMUX_CLAUDE_HOOK_CMUX_BIN": "cmux",
        },
    )

    managed_argv = _managed_replacement_argv(new_prompt)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
    confirmer = trust_confirmer(
        database, port, entry, control=control, argv=managed_argv
    )

    verdict = await confirmer.confirm_seat(binding)

    assert port.confirmed == [FRESH]
    assert verdict is not None
    assert verdict.confirmed is True
    assert control_operation_kinds(database) == [
        "channel.confirm_claimed",
        "channel.auto_confirmed",
    ]
    successor = anchors.active_for_cell("cell-demo")
    assert successor is not None
    assert successor.anchor_id != predecessor.anchor_id
    assert successor.session_id == SESSION_2
    assert successor.surface_uuid == FRESH.surface_uuid
    assert successor.workspace_uuid == FRESH.workspace_uuid
    assert successor.prompt_pattern == predecessor.prompt_pattern
    # The trusted baseline migrates OFF the retired wrapper shape: the
    # successor persists the replacement's own managed argv verbatim.
    assert successor.launch_argv_template == tuple(managed_argv)
    assert anchors.get(predecessor.anchor_id).state == "retired"
    rebound = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'channel_trust_anchor.rebound'"
    ).fetchone()
    assert rebound is not None
    payload = json.loads(str(rebound["payload_json"]))
    assert payload["template_migrated"] is True
    assert payload["predecessor_anchor_id"] == predecessor.anchor_id


@pytest.mark.asyncio
async def test_rotation_without_a_managed_launch_record_still_refuses_the_retired_wrapper_pair(  # noqa: E501
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """The same wrapper-to-managed rotation shape as above, but with NO
    ``managed_launches`` row proving the replacement's launch actually
    disabled the wrapper hooks. Nothing may infer that fact from the
    argv alone, so the retired ``--settings`` pair is ordinary drift:
    ``rebind`` refuses on argv shape, records ``channel.rebind_refused``
    with ``wrapper_settings_retired`` False, and the seat still falls
    through to the existing visible ``channel.approval_required`` path
    -- the fail-closed default the managed-launch proof must unlock,
    never bypass by default."""

    seed_cell(database)
    entry = trust_package(tmp_path)
    old_prompt = tmp_path / "runtimes" / ("a" * 40) / "prompts" / "claude-lead.md"
    new_prompt = tmp_path / "runtimes" / ("b" * 40) / "prompts" / "claude-lead.md"
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")

    anchors = ChannelTrustAnchors(database, events=EventStore(database))
    predecessor = anchors.capture(
        cell_id="cell-demo",
        profile_alias="max-a",
        entry_path=entry,
        package_root=entry.parents[2],
        channel_entry="server:hermes-control",
        launch_argv_template=_wrapper_launch_argv_template(old_prompt),
        workspace_uuid=LEAD.workspace_uuid,
        surface_uuid=LEAD.surface_uuid,
        session_id=SESSION,
        prompt_pattern=APPROVED_PROMPT_PATTERN,
    )
    binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        ref=FRESH,
    )
    # No managed_launches row is recorded for this generation at all.

    managed_argv = _managed_replacement_argv(new_prompt)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
    confirmer = trust_confirmer(
        database, port, entry, control=control, argv=managed_argv
    )

    verdict = await confirmer.confirm_seat(binding)

    assert port.confirmed == []
    assert verdict is not None
    assert verdict.confirmed is False
    assert control_operation_kinds(database) == [
        "channel.rebind_refused",
        "channel.approval_required",
    ]
    refusal = database.execute(
        "SELECT result_json FROM control_operations "
        "WHERE kind = 'channel.rebind_refused'"
    ).fetchone()
    assert refusal is not None
    refusal_result = json.loads(str(refusal["result_json"]))
    assert refusal_result["wrapper_settings_retired"] is False
    approval = database.execute(
        "SELECT result_json FROM control_operations "
        "WHERE kind = 'channel.approval_required'"
    ).fetchone()
    assert approval is not None
    approval_result = json.loads(str(approval["result_json"]))
    assert approval_result["first_failure"] == "argv_template_match"
    assert approval_result["stale_anchor_id"] == predecessor.anchor_id
    # The predecessor (retired session's) anchor is untouched.
    anchor = anchors.active_for_cell("cell-demo")
    assert anchor is not None
    assert anchor.anchor_id == predecessor.anchor_id
    assert anchor.session_id == SESSION


@pytest.mark.asyncio
async def test_rotation_with_real_artifact_drift_still_requires_visible_confirmation(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """A proven managed launch unlocks ONLY the retired wrapper
    ``--settings`` substitution -- it never waives the packaged
    CONTENT re-measurement. When the replacement's sidecar artifact
    genuinely differs (a real rebuild, not merely the wrapper
    retirement), ``rebind`` still refuses -- on content, not argv
    shape -- and the seat falls through to the existing visible
    ``channel.approval_required`` path with zero auto-confirm
    keypresses; the predecessor anchor stays active throughout."""

    seed_cell(database)
    entry = trust_package(tmp_path)
    old_prompt = tmp_path / "runtimes" / ("a" * 40) / "prompts" / "claude-lead.md"
    new_prompt = tmp_path / "runtimes" / ("b" * 40) / "prompts" / "claude-lead.md"
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")

    anchors = ChannelTrustAnchors(database, events=EventStore(database))
    predecessor = anchors.capture(
        cell_id="cell-demo",
        profile_alias="max-a",
        entry_path=entry,
        package_root=entry.parents[2],
        channel_entry="server:hermes-control",
        launch_argv_template=_wrapper_launch_argv_template(old_prompt),
        workspace_uuid=LEAD.workspace_uuid,
        surface_uuid=LEAD.surface_uuid,
        session_id=SESSION,
        prompt_pattern=APPROVED_PROMPT_PATTERN,
    )
    binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        ref=FRESH,
    )

    from hermes_orchestrator.managed_launches import record_managed_launch

    record_managed_launch(
        database,
        cell_id="cell-demo",
        session_id=SESSION_2,
        generation=binding.generation,
        settings_sha256="b" * 64,
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
    )
    # The replacement session's sidecar artifact was genuinely rebuilt
    # -- real content drift, distinct from the wrapper-retirement
    # substitution the managed-launch proof unlocks.
    entry.write_text(
        "console.log('a rotated, rebuilt binary');\n", encoding="utf-8"
    )

    managed_argv = _managed_replacement_argv(new_prompt)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
    confirmer = trust_confirmer(
        database, port, entry, control=control, argv=managed_argv
    )

    verdict = await confirmer.confirm_seat(binding)

    assert port.confirmed == []
    assert verdict is not None
    assert verdict.confirmed is False
    assert control_operation_kinds(database) == [
        "channel.rebind_refused",
        "channel.approval_required",
    ]
    refusal = database.execute(
        "SELECT result_json FROM control_operations "
        "WHERE kind = 'channel.rebind_refused'"
    ).fetchone()
    assert refusal is not None
    refusal_result = json.loads(str(refusal["result_json"]))
    # The managed launch WAS proven -- the refusal is on content, not
    # on the wrapper-retirement substitution itself.
    assert refusal_result["wrapper_settings_retired"] is True
    assert "does not match" in refusal_result["error"]
    approval = database.execute(
        "SELECT result_json FROM control_operations "
        "WHERE kind = 'channel.approval_required'"
    ).fetchone()
    assert approval is not None
    approval_result = json.loads(str(approval["result_json"]))
    assert approval_result["first_failure"] == "entry_sha256"
    assert approval_result["stale_anchor_id"] == predecessor.anchor_id
    anchor = anchors.active_for_cell("cell-demo")
    assert anchor is not None
    assert anchor.anchor_id == predecessor.anchor_id
    assert anchor.session_id == SESSION


def test_managed_hooks_disabled_is_true_when_the_newest_launch_proves_it(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    from hermes_orchestrator.cmux_surfaces import _managed_hooks_disabled
    from hermes_orchestrator.managed_launches import record_managed_launch

    seed_cell(database)
    binding = bind_demo_lead(bindings)
    record_managed_launch(
        database,
        cell_id="cell-demo",
        session_id=SESSION,
        generation=binding.generation,
        settings_sha256="a" * 64,
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
    )

    assert _managed_hooks_disabled(database, binding) is True


def test_managed_hooks_disabled_is_false_when_the_newest_launch_does_not_prove_it(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    from hermes_orchestrator.cmux_surfaces import _managed_hooks_disabled
    from hermes_orchestrator.managed_launches import record_managed_launch

    seed_cell(database)
    binding = bind_demo_lead(bindings)
    # A launch record exists for this exact generation, but its env
    # never carried the managed hooks-disabled flag.
    record_managed_launch(
        database,
        cell_id="cell-demo",
        session_id=SESSION,
        generation=binding.generation,
        settings_sha256="a" * 64,
        env={},
    )

    assert _managed_hooks_disabled(database, binding) is False


def test_managed_hooks_disabled_is_false_with_no_managed_launch_row(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    from hermes_orchestrator.cmux_surfaces import _managed_hooks_disabled

    seed_cell(database)
    binding = bind_demo_lead(bindings)

    assert _managed_hooks_disabled(database, binding) is False


def test_managed_hooks_disabled_is_false_for_a_binding_without_a_cell(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """An orchestrator binding names no cell/session at all -- the
    early-return guard, never a lookup against a mismatched row."""

    from hermes_orchestrator.cmux_surfaces import _managed_hooks_disabled

    orchestrator = bindings.bind_orchestrator(ORCH)

    assert _managed_hooks_disabled(database, orchestrator) is False


# ---------------------------------------------------------------------------
# INFRA-302 operator correction: a visible cmux takeover staged beside the
# still-active incumbent. ``lead_seat_for``/``lead_seat_row`` resolve a
# session's staged replacement seat only under a real, acknowledged
# ``handoffs`` row naming that exact session/profile AND a live, unexpired
# ``handoff_execution_permits`` row for the same identities -- never a
# session-ordered fallback -- and ``residual()``/``CmuxResidualSweep``
# never touch it.
# ---------------------------------------------------------------------------


def _valid_handoff_document(cell_id: str) -> object:
    from hermes_orchestrator.handoffs import HandoffDocument, HandoffTest

    return HandoffDocument(
        cell_id=cell_id,
        objective="Hand off to the staged replacement.",
        status="Implementation is ready for transfer.",
        decisions=["Keep the existing public interface."],
        branch="feature/demo",
        commits=["abc123 feat: demo"],
        pull_request="https://github.example/pull/1",
        modified_files=["src/demo.py"],
        tests=[HandoffTest(command="pytest", outcome="all green")],
        blockers=[],
        remaining_steps=["None."],
        commands=["pytest"],
        environment_notes=["n/a"],
        risks=[],
        next_action="Continue the remaining work.",
    )


def stage_takeover_permit(
    database: Database,
    *,
    cell_id: str = "cell-demo",
    project_key: str = "demo",
    incumbent_session_id: str = SESSION,
    replacement_session_id: str = SESSION_2,
    replacement_profile_alias: str = "max-a",
    now: datetime = NOW,
    ttl_minutes: int = 45,
):
    """Durably stage a real acknowledged handoff plus a live, unexpired
    execution permit naming ``replacement_session_id``/
    ``replacement_profile_alias`` as ``cell_id``'s replacement -- the
    exact durable shape ``STAGED_REPLACEMENT_SQL`` requires. Uses the
    real ``HandoffService``/``HandoffExecutionPermits`` write paths, as
    a genuine rotation would, against a cell whose ``project_cells``
    row already names ``incumbent_session_id`` as the live owner (see
    ``seed_cell``)."""

    from datetime import timedelta
    from uuid import UUID

    from hermes_orchestrator.handoff_permits import HandoffExecutionPermits
    from hermes_orchestrator.handoffs import HandoffService

    handoffs = HandoffService(database, now=lambda: now)
    record = handoffs.submit(_valid_handoff_document(cell_id))
    permits = HandoffExecutionPermits(
        database, now=lambda: now, ttl=timedelta(minutes=ttl_minutes)
    )
    permit = permits.issue(
        handoff_id=record.handoff_id,
        cell_id=cell_id,
        project_key=project_key,
        incumbent_session_id=incumbent_session_id,
        replacement_session_id=replacement_session_id,
        replacement_profile_alias=replacement_profile_alias,
        worktree=None,
        head_sha=None,
        work_claim_id=None,
    )
    acknowledged = handoffs.acknowledge(
        record.handoff_id,
        UUID(replacement_session_id),
        "Continue the remaining work.",
        profile_alias=replacement_profile_alias,
    )
    return acknowledged, permit, permits


def stage_failed_launch_reseat(
    database: Database,
    *,
    reseat_id: str = "reseat-1",
    cell_id: str = "cell-demo",
    project_key: str = "demo",
    issue_id: str = "issue-1",
    incumbent_session_id: str = SESSION,
    incumbent_profile_alias: str = "max-a",
    incumbent_generation: int = 1,
    replacement_session_id: str = SESSION_2,
    replacement_profile_alias: str = "max-a",
    assignment_id: str = "assignment-1",
    state: str = "staged",
    now: datetime = NOW,
) -> None:
    """Durably stage a FAILED-LAUNCH RESEAT row (migration 0096,
    INFRA-302 reopened) naming ``replacement_session_id``/
    ``replacement_profile_alias`` as ``cell_id``'s replacement -- the
    exact durable shape ``STAGED_REPLACEMENT_SQL``'s reseat clause
    requires. Deliberately writes NO handoff and NO permit at all: a
    failed-launch reseat is never a handoff."""

    stamp = now.isoformat()
    database.execute(
        "INSERT INTO failed_launch_reseats("
        "reseat_id, project_key, cell_id, issue_id, "
        "incumbent_session_id, incumbent_profile_alias, "
        "incumbent_generation, replacement_session_id, "
        "replacement_profile_alias, assignment_id, state, "
        "created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            reseat_id,
            project_key,
            cell_id,
            issue_id,
            incumbent_session_id,
            incumbent_profile_alias,
            incumbent_generation,
            replacement_session_id,
            replacement_profile_alias,
            assignment_id,
            state,
            stamp,
            stamp,
        ),
    )


def test_lead_seat_for_resolves_the_active_seat_and_the_staged_replacement(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database, state="handoff_required")
    incumbent = bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)

    stage_takeover_permit(database)

    own_seat = bindings.lead_seat_for("cell-demo", SESSION)
    assert own_seat is not None
    assert own_seat.binding_id == incumbent.binding_id
    assert own_seat.state == "active"

    replacement_seat = bindings.lead_seat_for("cell-demo", SESSION_2)
    assert replacement_seat is not None
    assert replacement_seat.binding_id == staged.binding_id
    assert replacement_seat.state == "residual"

    # Never a session-ordered fallback: a foreign session resolves nothing,
    # even with an active incumbent and a staged replacement both present.
    foreign_session = "66666666-0000-4000-8000-000000000000"
    assert bindings.lead_seat_for("cell-demo", foreign_session) is None


def test_lead_seat_for_never_resolves_an_ordinary_residual(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database, state="handoff_required")
    bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    bindings.bind_intent(intent.intent_id, ref=FRESH)

    # No handoff/permit evidence at all: an ordinary write-ahead residual
    # never resolves as anyone's seat.
    assert bindings.lead_seat_for("cell-demo", SESSION_2) is None


def test_lead_seat_for_refuses_a_revoked_permit(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database, state="handoff_required")
    bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    bindings.bind_intent(intent.intent_id, ref=FRESH)
    _acknowledged, permit, permits = stage_takeover_permit(database)
    assert bindings.lead_seat_for("cell-demo", SESSION_2) is not None

    permits.revoke(permit.permit_id, reason="test: superseded")

    assert bindings.lead_seat_for("cell-demo", SESSION_2) is None


def test_lead_seat_for_refuses_an_expired_permit(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database, state="handoff_required")
    bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    bindings.bind_intent(intent.intent_id, ref=FRESH)

    stage_takeover_permit(database, ttl_minutes=-5)

    assert bindings.lead_seat_for("cell-demo", SESSION_2) is None


def test_lead_seat_for_refuses_when_a_newer_handoff_supersedes(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database, state="handoff_required")
    bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    bindings.bind_intent(intent.intent_id, ref=FRESH)
    stage_takeover_permit(database)
    assert bindings.lead_seat_for("cell-demo", SESSION_2) is not None

    from hermes_orchestrator.handoffs import HandoffService

    # 28fdca75 packet 3: a fresh handoff merely SUBMITTED for the same
    # cell never supersedes the staged seat -- while the takeover's owner
    # is live it cannot be acknowledged, and the owner's already-staged,
    # still-permitted seat must stay recognizable.
    newer = HandoffService(database).submit(_valid_handoff_document("cell-demo"))
    assert bindings.lead_seat_for("cell-demo", SESSION_2) is not None

    # Only a newer ACKNOWLEDGED handoff (a different replacement chosen
    # under a later, legitimately owned rotation) supersedes it.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE handoffs SET state = 'acknowledged', "
            "replacement_session_id = ?, replacement_profile_alias = 'max-b' "
            "WHERE handoff_id = ?",
            ("33333333-3333-4333-8333-333333333333", newer.handoff_id),
        )
    assert bindings.lead_seat_for("cell-demo", SESSION_2) is None


def test_lead_seat_for_refuses_when_the_profile_differs(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database, state="handoff_required")
    bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    bindings.bind_intent(intent.intent_id, ref=FRESH)
    # The handoff/permit select a DIFFERENT profile than the residual
    # binding actually carries.
    stage_takeover_permit(database, replacement_profile_alias="max-b")

    assert bindings.lead_seat_for("cell-demo", SESSION_2) is None


def test_residual_excludes_the_staged_seat_but_lists_ordinary_residue(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database, state="handoff_required")
    bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    stage_takeover_permit(database)

    other_intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-other",
        session_id=HARNESS_SESSION,
        profile_alias="max-a",
    )
    ordinary = bindings.bind_intent(other_intent.intent_id, ref=HARNESS)

    residual_ids = {binding.binding_id for binding in bindings.residual()}
    assert staged.binding_id not in residual_ids
    assert ordinary.binding_id in residual_ids

    cell_residual_ids = {
        binding.binding_id for binding in bindings.residual_for_cell("cell-demo")
    }
    assert staged.binding_id not in cell_residual_ids


@pytest.mark.asyncio
async def test_residual_sweep_leaves_the_staged_seat_untouched_while_closing(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database, state="handoff_required")
    bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    stage_takeover_permit(database)

    ordinary_residual, _active = _seed_rotated_residual(
        bindings,
        cell_id="cell-other",
        residual_ref=HARNESS,
        active_ref=THIRD,
        session_id=HARNESS_SESSION,
        active_session_id=NEW_PROJECT_SESSION,
    )
    port = FakePort(live={LEAD, FRESH, HARNESS, THIRD})

    report = await _residual_sweep(database, bindings, port).tick()

    assert report.closed == (ordinary_residual.binding_id,)
    assert bindings.get(staged.binding_id).state == "residual"
    assert staged.workspace_uuid not in port.closed


# ---------------------------------------------------------------------------
# INFRA-302 reopened (operator correction 2026-09-13): a FAILED-LAUNCH
# RESEAT stages its replacement seat the same way a takeover does, but
# issues no handoff and no permit -- its durable authority is a
# ``failed_launch_reseats`` row in state 'staged'. ``residual()``/
# ``CmuxResidualSweep`` must skip it exactly as they skip a
# handoff-staged seat.
# ---------------------------------------------------------------------------


def test_residual_excludes_a_reseat_staged_seat_but_lists_ordinary_residue(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database)
    bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    stage_failed_launch_reseat(database)

    other_intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-other",
        session_id=HARNESS_SESSION,
        profile_alias="max-a",
    )
    ordinary = bindings.bind_intent(other_intent.intent_id, ref=HARNESS)

    residual_ids = {binding.binding_id for binding in bindings.residual()}
    assert staged.binding_id not in residual_ids
    assert ordinary.binding_id in residual_ids

    cell_residual_ids = {
        binding.binding_id for binding in bindings.residual_for_cell("cell-demo")
    }
    assert staged.binding_id not in cell_residual_ids


def test_residual_includes_a_reseat_not_in_staged_state(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A reseat that has moved past 'staged' (transferred, completed,
    or abandoned) no longer exempts its named row -- after a transfer
    the row is promoted to active anyway, so a residual row still
    naming it is plain residue."""

    seed_cell(database)
    bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    no_longer_staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    stage_failed_launch_reseat(database, state="abandoned")

    residual_ids = {binding.binding_id for binding in bindings.residual()}
    assert no_longer_staged.binding_id in residual_ids


@pytest.mark.asyncio
async def test_residual_sweep_leaves_a_reseat_staged_seat_untouched_while_closing(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_cell(database)
    bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    stage_failed_launch_reseat(database)

    ordinary_residual, _active = _seed_rotated_residual(
        bindings,
        cell_id="cell-other",
        residual_ref=HARNESS,
        active_ref=THIRD,
        session_id=HARNESS_SESSION,
        active_session_id=NEW_PROJECT_SESSION,
    )
    port = FakePort(live={LEAD, FRESH, HARNESS, THIRD})

    report = await _residual_sweep(database, bindings, port).tick()

    assert report.closed == (ordinary_residual.binding_id,)
    assert bindings.get(staged.binding_id).state == "residual"
    assert staged.workspace_uuid not in port.closed


def test_swap_within_promotes_the_staged_seat_and_retires_the_incumbent(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    incumbent = bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)

    with database.transaction() as connection:
        bindings.swap_within(
            connection, staged=staged, incumbent=incumbent, stamp=NOW.isoformat()
        )

    promoted = bindings.get(staged.binding_id)
    retired = bindings.get(incumbent.binding_id)
    assert promoted.state == "active"
    assert retired.state == "residual"
    active_count = database.scalar(
        "SELECT COUNT(*) FROM cmux_surface_bindings WHERE cell_id = 'cell-demo' "
        "AND role = 'lead' AND state = 'active'"
    )
    assert int(active_count) == 1


def test_swap_within_refuses_a_staged_row_that_is_not_residual(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    incumbent = bind_demo_lead(bindings)
    already_active_elsewhere = bind_harness_lead(bindings)
    before = database.scalar("SELECT COUNT(*) FROM cmux_surface_bindings")

    with pytest.raises(CmuxBindingConflict), database.transaction() as connection:
        bindings.swap_within(
            connection,
            staged=already_active_elsewhere,
            incumbent=incumbent,
            stamp=NOW.isoformat(),
        )

    assert database.scalar("SELECT COUNT(*) FROM cmux_surface_bindings") == before
    assert bindings.get(incumbent.binding_id).state == "active"
    assert bindings.get(already_active_elsewhere.binding_id).state == "active"


def test_swap_within_refuses_an_incumbent_that_is_not_active(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    incumbent = bind_demo_lead(bindings)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    # The "incumbent" passed in is itself residual, not active.
    not_actually_incumbent = staged
    before = database.scalar("SELECT COUNT(*) FROM cmux_surface_bindings")

    with pytest.raises(CmuxBindingConflict), database.transaction() as connection:
        bindings.swap_within(
            connection,
            staged=staged,
            incumbent=not_actually_incumbent,
            stamp=NOW.isoformat(),
        )

    assert database.scalar("SELECT COUNT(*) FROM cmux_surface_bindings") == before
    assert bindings.get(incumbent.binding_id).state == "active"
    assert bindings.get(staged.binding_id).state == "residual"


def test_swap_within_refuses_a_staged_seat_of_a_different_cell(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    incumbent = bind_demo_lead(bindings)
    harness_intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-harness",
        session_id=SESSION_2,
        profile_alias="max-a",
        lane_role="harness",
    )
    foreign_staged = bindings.bind_intent(harness_intent.intent_id, ref=FRESH)
    before = database.scalar("SELECT COUNT(*) FROM cmux_surface_bindings")

    with pytest.raises(CmuxBindingConflict), database.transaction() as connection:
        bindings.swap_within(
            connection,
            staged=foreign_staged,
            incumbent=incumbent,
            stamp=NOW.isoformat(),
        )

    assert database.scalar("SELECT COUNT(*) FROM cmux_surface_bindings") == before
    assert bindings.get(incumbent.binding_id).state == "active"
    assert bindings.get(foreign_staged.binding_id).state == "residual"


@pytest.mark.asyncio
async def test_lead_seater_stage_with_an_active_incumbent_seats_a_residual(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    incumbent = bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    lead_seater = seater(bindings, port)
    classic_command = f"claude --resume {SESSION_2} {SKIP_PERMISSIONS_FLAG}"

    staged = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )

    assert staged is not None
    assert staged.state == "residual"
    assert staged.session_id == SESSION_2
    assert bindings.get(incumbent.binding_id).state == "active"
    [created] = port.created
    assert created["command"] == classic_command
    assert port.resumes == [(FRESH, classic_command)]
    intent_row = database.execute(
        "SELECT state FROM cmux_activation_intents WHERE binding_id = ?",
        (staged.binding_id,),
    ).fetchone()
    assert intent_row is not None
    assert str(intent_row["state"]) == "bound"


@pytest.mark.asyncio
async def test_lead_seater_stage_is_idempotent_on_the_staged_seat(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A second ``stage()`` call reuses the row -- ``lead_seat_for``
    resolves it as the exact staged replacement once the durable
    handoff/permit evidence names it, exactly as a real rotation's
    replacement first-turn acknowledgement would produce between the
    two calls."""

    seed_cell(database, state="handoff_required")
    bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    lead_seater = seater(bindings, port)

    first = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )
    stage_takeover_permit(database)

    second = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
    )

    assert second.binding_id == first.binding_id
    assert len(port.created) == 1


def _incumbent_launch_packages(
    incumbent_path: Path,
) -> Callable[[str, int], object]:
    from hermes_orchestrator.launch_packages import LaunchPackage

    def launch_packages(seat_id: str, generation: int):
        return LaunchPackage(
            content_hash="a" * 64,
            role="implementer",
            runtime="claude-code",
            model="incumbent-model",
            capabilities=(),
            instructions_path=incumbent_path,
            required_skills=(),
            optional_skills=(),
            goal="incumbent goal",
        )

    return launch_packages


@pytest.mark.asyncio
async def test_lead_seater_stage_launches_the_frozen_replacement_package(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-302 packet 7: ``stage``'s actual launch must consume the
    package FROZEN at preflight time for the REPLACEMENT -- never
    ``_seat_command_parts``'s ordinary resolution of the cell's
    CURRENT (incumbent) worker generation. Preflight, the exact
    ``create_workspace`` command the fake port captures, and the
    ``managed_launches`` command row it produces must all name the
    replacement's model and instructions, never the incumbent's."""

    incumbent_path = Path(f"/state/packages/{'a' * 64}/instructions.md")
    replacement_path = Path(f"/state/packages/{'b' * 64}/instructions.md")

    def replacement_packages(project_key: str, cell_id: str):
        return _package_preview(
            replacement_path, "replacement-model", content_hash="b" * 64
        )

    bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    lead_seater = seater(
        bindings,
        port,
        launch_packages=_incumbent_launch_packages(incumbent_path),
        worker_generations=lambda cell_id: 1,
        replacement_packages=replacement_packages,
    )
    classic_command = f"claude --resume {SESSION_2} {SKIP_PERMISSIONS_FLAG}"

    preflighted = lead_seater.preflight_resume_command(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    assert str(replacement_path) in preflighted
    assert "replacement-model" in preflighted
    assert str(incumbent_path) not in preflighted
    assert "incumbent-model" not in preflighted

    staged = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )

    assert staged is not None
    [created] = port.created
    actual_command = str(created["command"])
    assert str(replacement_path) in actual_command
    assert "replacement-model" in actual_command
    assert str(incumbent_path) not in actual_command
    assert "incumbent-model" not in actual_command

    launch_row = database.execute(
        "SELECT command FROM managed_launches ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    assert launch_row is not None
    recorded_command = str(launch_row["command"])
    assert str(replacement_path) in recorded_command
    assert "replacement-model" in recorded_command
    assert str(incumbent_path) not in recorded_command
    assert "incumbent-model" not in recorded_command

    # INFRA-302: this is the durable identity ``cells._finalize_transfer``
    # must consume (through ``SeatPackageBinder.bind_seat``, out of this
    # packet's owned files) so the post-transfer ``seat_package_bindings``
    # row also names the replacement -- see ``FrozenReplacementPackages``.
    from hermes_orchestrator.launch_packages import FrozenReplacementPackages

    frozen = FrozenReplacementPackages(database).get("cell-demo", SESSION_2)
    assert frozen is not None
    assert frozen.content_hash == "b" * 64
    assert frozen.model == "replacement-model"
    assert frozen.instructions_path == replacement_path


@pytest.mark.asyncio
async def test_lead_seater_stage_refuses_on_replacement_package_drift(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-302 packet 7 (required drift coverage): the resolver's
    LIVE answer changes between ``preflight_resume_command`` and
    ``stage`` (a role/prompt-file change mid-flight) -- the staged
    launch must refuse outright, with the incumbent left authoritative
    and ZERO workspace created, never silently launch (or attribute)
    the newly-live package."""

    from hermes_orchestrator.cmux_surfaces import ReplacementPackageDrift

    incumbent_path = Path(f"/state/packages/{'a' * 64}/instructions.md")
    frozen_path = Path(f"/state/packages/{'b' * 64}/instructions.md")
    drifted_path = Path(f"/state/packages/{'c' * 64}/instructions.md")

    live_hash = {"value": "b" * 64}

    def replacement_packages(project_key: str, cell_id: str):
        if live_hash["value"] == "b" * 64:
            return _package_preview(
                frozen_path, "replacement-model", content_hash="b" * 64
            )
        return _package_preview(
            drifted_path, "drifted-model", content_hash=live_hash["value"]
        )

    bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    lead_seater = seater(
        bindings,
        port,
        launch_packages=_incumbent_launch_packages(incumbent_path),
        worker_generations=lambda cell_id: 1,
        replacement_packages=replacement_packages,
    )
    classic_command = f"claude --resume {SESSION_2} {SKIP_PERMISSIONS_FLAG}"

    lead_seater.preflight_resume_command(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )

    # The live configuration changes AFTER preflight froze "b" * 64 --
    # exactly the window packet 7 identifies.
    live_hash["value"] = "c" * 64

    with pytest.raises(ReplacementPackageDrift):
        await lead_seater.stage(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION_2,
            profile_alias="max-a",
            classic_command=classic_command,
        )

    assert port.created == []
    assert bindings.lead_seat_for("cell-demo", SESSION_2) is None
    incumbent = bindings.active_lead("cell-demo")
    assert incumbent is not None
    assert incumbent.session_id == SESSION
    assert (
        database.execute("SELECT COUNT(*) FROM managed_launches").fetchone()[0]
        == 0
    )


# ---------------------------------------------------------------------------
# INFRA-281: visible rotation phase labels. A staged (INFRA-302)
# visible-takeover replacement is cosmetically labeled "(starting
# replacement)" and the still-active incumbent it sits beside is
# labeled "(retiring)" for as long as the rotation is in flight, purely
# so an operator watching cmux can tell the two panes apart -- neither
# label is ever consulted by matching/ownership logic itself (``builder_
# seats.lead_surface_titles`` strips both back off; see
# ``test_builder_seats.py``). A rename failure is always best-effort and
# must never fail, retry, or otherwise change the rotation it labels.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lead_seater_stage_labels_the_staged_pane_and_the_retiring_incumbent(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    from hermes_orchestrator.cmux_surfaces import (
        RETIRING_PHASE,
        STARTING_REPLACEMENT_PHASE,
        seat_phase_title,
        seat_workspace_title,
    )

    incumbent = bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    lead_seater = seater(bindings, port)
    classic_command = f"claude --resume {SESSION_2} {SKIP_PERMISSIONS_FLAG}"

    staged = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )

    assert staged is not None
    plain_title = seat_workspace_title("demo", "development")
    assert port.titles[incumbent.workspace_uuid] == seat_phase_title(
        plain_title, RETIRING_PHASE
    )
    assert port.titles[staged.workspace_uuid] == seat_phase_title(
        plain_title, STARTING_REPLACEMENT_PHASE
    )
    # Correction eebec598 packet 4: both labels come from the one
    # ``_apply_stage_phase_labels`` pass after the launch -- the
    # incumbent is labeled first, and the staged pane is renamed exactly
    # once (no plain-title-then-label flicker from ``_launch``).
    assert [uuid for uuid, _ in port.renames].count(staged.workspace_uuid) == 1
    incumbent_rename = next(
        title for uuid, title in port.renames if uuid == incumbent.workspace_uuid
    )
    staged_rename = next(
        title for uuid, title in port.renames if uuid == staged.workspace_uuid
    )
    assert port.renames.index((incumbent.workspace_uuid, incumbent_rename)) < (
        port.renames.index((staged.workspace_uuid, staged_rename))
    )


@pytest.mark.asyncio
async def test_lead_seater_stage_reuse_relabels_after_a_refused_transfer_retry(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-281 correction (packet 4): a refused cell transfer restores
    the incumbent's plain title (``LeadRotation``'s own recovery, not
    this class's), and the retry goes through ``stage()``'s early
    ``_reuse`` return for the already-staged successor. Both labels
    must be re-derived from the staged/active binding pair on that
    reuse path too, not only on a fresh stage."""

    from hermes_orchestrator.cmux_surfaces import (
        RETIRING_PHASE,
        STARTING_REPLACEMENT_PHASE,
        seat_phase_title,
        seat_workspace_title,
    )

    seed_cell(database, state="handoff_required")
    incumbent = bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    lead_seater = seater(bindings, port)
    classic_command = f"claude --resume {SESSION_2} {SKIP_PERMISSIONS_FLAG}"

    staged = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    assert staged is not None
    plain_title = seat_workspace_title("demo", "development")

    # Mirrors ``LeadRotation``'s own refused-transfer compensation
    # (lead_rotation.py:2383): the incumbent's title is restored to
    # plain, leaving it unlabeled while the staged pane still reads
    # "(starting replacement)".
    await port.rename_workspace(incumbent.workspace_uuid, plain_title)
    # The durable handoff/permit evidence a genuine rotation's
    # replacement first-turn acknowledgement would produce between the
    # two calls -- without it ``lead_seat_for`` cannot resolve the
    # staged row as this session's own seat, exactly like
    # ``test_lead_seater_stage_is_idempotent_on_the_staged_seat``.
    stage_takeover_permit(database)

    retried = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )

    assert retried is not None
    assert retried.binding_id == staged.binding_id
    assert port.titles[incumbent.workspace_uuid] == seat_phase_title(
        plain_title, RETIRING_PHASE
    )
    assert port.titles[staged.workspace_uuid] == seat_phase_title(
        plain_title, STARTING_REPLACEMENT_PHASE
    )


@pytest.mark.asyncio
async def test_lead_seater_stage_reuse_is_a_noop_once_already_promoted(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Once the staged seat is itself the cell's active lead (the
    transfer already committed and ``relabel_promoted`` already ran),
    a reused ``stage()`` call must not resurrect either phase label --
    there is no longer a distinct incumbent beside it to retire."""

    incumbent = bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    lead_seater = seater(bindings, port)
    classic_command = f"claude --resume {SESSION_2} {SKIP_PERMISSIONS_FLAG}"

    staged = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    assert staged is not None
    with database.transaction() as connection:
        bindings.swap_within(
            connection,
            staged=bindings.get(staged.binding_id),
            incumbent=bindings.get(incumbent.binding_id),
            stamp=NOW.isoformat(),
        )
    port.renames.clear()

    reused = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )

    assert reused is not None
    assert reused.binding_id == staged.binding_id
    assert port.renames == []


@pytest.mark.asyncio
async def test_lead_seater_stage_abandoned_restores_the_incumbent_title(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A staged launch that never completes (INFRA-281) must leave the
    incumbent's title exactly as it found it -- the "(retiring)" label
    would otherwise strand the operator's cmux view describing a
    takeover that never actually happened."""

    from hermes_orchestrator.cmux import CmuxError
    from hermes_orchestrator.cmux_surfaces import seat_workspace_title

    incumbent = bind_demo_lead(bindings)
    port = FakePort(
        next_refs=[FRESH], fail={"set_surface_resume": CmuxError("refused")}
    )
    lead_seater = seater(bindings, port)
    classic_command = f"claude --resume {SESSION_2} {SKIP_PERMISSIONS_FLAG}"

    with pytest.raises(CmuxError):
        await lead_seater.stage(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION_2,
            profile_alias="max-a",
            classic_command=classic_command,
        )

    assert port.titles[incumbent.workspace_uuid] == seat_workspace_title(
        "demo", "development"
    )
    # The abandoned staged workspace itself was compensated (closed),
    # never left as an unowned live surface.
    assert FRESH.workspace_uuid in port.closed
    assert bindings.get(incumbent.binding_id).state == "active"


@pytest.mark.asyncio
async def test_relabel_promoted_restores_the_plain_title(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """``relabel_promoted`` (called by ``LeadRotation._completion_report``
    right after ``cells.rotate`` commits a staged transfer) strips the
    "(starting replacement)" label a promoted seat still carries back
    to its plain operator title -- best-effort, and never raises even
    when the rename itself fails."""

    from hermes_orchestrator.cmux import CmuxError
    from hermes_orchestrator.cmux_surfaces import (
        STARTING_REPLACEMENT_PHASE,
        seat_phase_title,
        seat_workspace_title,
    )

    bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    lead_seater = seater(bindings, port)
    classic_command = f"claude --resume {SESSION_2} {SKIP_PERMISSIONS_FLAG}"
    staged = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    assert staged is not None
    plain_title = seat_workspace_title("demo", "development")
    assert port.titles[staged.workspace_uuid] == seat_phase_title(
        plain_title, STARTING_REPLACEMENT_PHASE
    )

    await lead_seater.relabel_promoted(staged)

    assert port.titles[staged.workspace_uuid] == plain_title

    # Best-effort: a rename failure is swallowed, never raised.
    failing_port = FakePort(fail={"rename_workspace": CmuxError("refused")})
    failing_seater = seater(bindings, failing_port)
    await failing_seater.relabel_promoted(staged)
    assert failing_port.renames == []


# ---------------------------------------------------------------------------
# INFRA-302 packet 5 (Merger correction 9c9f9386 packet 7 reopened): the
# commit-time preflight (``cells.rotate``'s ``preflight`` hook, which calls
# ``preflight_resume_command`` again) must never silently overwrite an
# already-LAUNCHED frozen replacement identity, the frozen package must be
# provably bindable once it is durably stored, and a STAGED replacement's
# provider-session evidence must never be attributed to the incumbent's
# still-current worker generation. These tests exercise the real
# ``CmuxLeadSeater`` over the fake port, real ``RolePackageStore``/
# ``LaunchPackageMaterializer``/``SeatPackageBinder`` stores, and a real
# (non-fake) replacement-package resolver/materializer mirroring
# ``runtime._preview_replacement_package``/``_materialize_replacement_
# package`` byte-for-byte, so "package B"/"package C" are genuine distinct
# role-package snapshots, not bare tuples.
# ---------------------------------------------------------------------------


def _real_replacement_collaborators(
    store: object,
    materializer: object,
    live_settings: list[object],
) -> tuple[Callable[[str, str], object | None], Callable[[str, str, str], object]]:
    """Real (non-fake) ``replacement_packages``/
    ``replacement_package_materializer`` collaborators, mirroring
    ``runtime._preview_replacement_package``/
    ``_materialize_replacement_package`` exactly -- resolved against
    whatever settings object ``live_settings[0]`` currently holds, so
    a test can swap it mid-flight to model a live role-configuration
    change between preflight and a later preflight/stage call."""

    from hermes_orchestrator.launch_packages import LaunchPackageError
    from hermes_orchestrator.runtime import resolve_prompt_file
    from hermes_orchestrator.seat_packages import SeatPackageBinder

    def preview(project_key: str, cell_id: str) -> object | None:
        binder = SeatPackageBinder(
            store, settings=live_settings[0], prompt_resolver=resolve_prompt_file
        )
        snapshot = binder.preview_snapshot(project_key, "implementer")
        if snapshot is None:
            return None
        return materializer.preview(snapshot)

    def materialize(project_key: str, cell_id: str, content_hash: str) -> object:
        binder = SeatPackageBinder(
            store, settings=live_settings[0], prompt_resolver=resolve_prompt_file
        )
        snapshot = binder.preview_snapshot(project_key, "implementer")
        if snapshot is None or snapshot.content_hash != content_hash:
            raise LaunchPackageError(
                "replacement_package_drift",
                f"replacement package for {project_key!r} resolved to "
                f"{None if snapshot is None else snapshot.content_hash!r}, "
                f"not the frozen {content_hash!r}",
            )
        store.store(snapshot)
        return materializer.for_hash(content_hash)

    return preview, materialize


@pytest.mark.asyncio
async def test_repeat_preflight_reuses_the_frozen_identity_until_something_launches(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """INFRA-302 packet 5 (required test 3): a repeat preflight before
    anything is staged is idempotent when live resolution agrees, and
    may supersede a stale row when live resolution changes (nothing
    launched yet to protect) -- then, once the replacement is staged
    and a RESTART hands the transfer a brand-new ``CmuxLeadSeater``
    instance, a repeat preflight at that boundary (live resolution
    unchanged) never rewrites the now-launched frozen identity."""

    from hermes_orchestrator.cmux_surfaces import CmuxLeadSeater
    from hermes_orchestrator.launch_packages import (
        FrozenReplacementPackages,
        LaunchPackageMaterializer,
    )
    from hermes_orchestrator.role_packages import RolePackageStore

    store = RolePackageStore(database)
    settings_b = _variant_settings(
        tmp_path_factory, prompt_text="# lead\n\nPackage B.\n", model="model-b"
    )
    settings_c = _variant_settings(
        tmp_path_factory, prompt_text="# lead\n\nPackage C.\n", model="model-c"
    )
    materializer = LaunchPackageMaterializer(
        store, root=settings_b.state_dir / "packages"
    )
    live_settings = [settings_b]
    preview, materialize = _real_replacement_collaborators(
        store, materializer, live_settings
    )

    seed_cell(database, state="handoff_required")
    bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    lead_seater = seater(
        bindings,
        port,
        worker_generations=lambda cell_id: 1,
        replacement_packages=preview,
        replacement_package_materializer=materialize,
    )
    classic_command = f"claude --resume {SESSION_2} {SKIP_PERMISSIONS_FLAG}"

    lead_seater.preflight_resume_command(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    first = FrozenReplacementPackages(database).get("cell-demo", SESSION_2)
    assert first is not None
    b_hash = first.content_hash

    # A repeat preflight with the IDENTICAL live resolution changes
    # nothing -- not even ``frozen_at``.
    lead_seater.preflight_resume_command(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    still_b = FrozenReplacementPackages(database).get("cell-demo", SESSION_2)
    assert still_b is not None
    assert still_b.content_hash == b_hash
    assert still_b.frozen_at == first.frozen_at

    # Nothing has launched yet: a live configuration change is a
    # harmless attribution correction, not a drift refusal.
    live_settings[0] = settings_c
    lead_seater.preflight_resume_command(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    replaced = FrozenReplacementPackages(database).get("cell-demo", SESSION_2)
    assert replaced is not None
    assert replaced.content_hash != b_hash
    c_hash = replaced.content_hash

    staged = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    assert staged is not None
    [created] = port.created
    assert "model-c" in str(created["command"])

    # The replacement's own acknowledgement (``prepare_takeover``) is
    # now durable, exactly as ``test_lead_seater_stage_is_idempotent_
    # on_the_staged_seat`` sets it up after its own ``stage()`` call.
    stage_takeover_permit(database)

    # A RESTART hands the transfer a brand-new ``CmuxLeadSeater``
    # instance over the SAME durable bindings/database -- the commit-
    # time preflight (``cells.rotate``'s ``preflight`` hook) runs
    # again, with live resolution UNCHANGED, and must reuse the
    # already-launched frozen identity rather than rewriting it.
    restarted_seater = seater(
        bindings,
        port,
        worker_generations=lambda cell_id: 1,
        replacement_packages=preview,
        replacement_package_materializer=materialize,
    )
    assert isinstance(restarted_seater, CmuxLeadSeater)
    restarted_seater.preflight_resume_command(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    after_restart = FrozenReplacementPackages(database).get("cell-demo", SESSION_2)
    assert after_restart is not None
    assert after_restart.content_hash == c_hash

    # The staged seat and its materialized package are still intact
    # and re-stageable (idempotent reuse), losing nothing.
    restaged = await restarted_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    assert restaged is not None
    assert restaged.binding_id == staged.binding_id
    assert len(port.created) == 1


@pytest.mark.asyncio
async def test_repeat_preflight_after_launch_refuses_drift_keeps_package_bindable(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """INFRA-302 packet 5 (required test 1): stage/materialize package
    B, change live configuration to C during readiness, then run the
    commit-time preflight again -- B remains the frozen/running
    identity and is provably bindable; C is refused outright and can
    never be bound (it was never durably stored), so a transfer can
    never commit with C's attribution or a missing package binding."""

    from hermes_orchestrator.cmux_surfaces import ReplacementPackageDrift
    from hermes_orchestrator.launch_packages import (
        FrozenReplacementPackages,
        LaunchPackageMaterializer,
    )
    from hermes_orchestrator.role_packages import RolePackageStore
    from hermes_orchestrator.runtime import resolve_prompt_file
    from hermes_orchestrator.seat_packages import (
        FrozenPackageNotStored,
        SeatPackageBinder,
    )

    store = RolePackageStore(database)
    settings_b = _variant_settings(
        tmp_path_factory, prompt_text="# lead\n\nPackage B.\n", model="model-b"
    )
    settings_c = _variant_settings(
        tmp_path_factory, prompt_text="# lead\n\nPackage C.\n", model="model-c"
    )
    materializer = LaunchPackageMaterializer(
        store, root=settings_b.state_dir / "packages"
    )
    live_settings = [settings_b]
    preview, materialize = _real_replacement_collaborators(
        store, materializer, live_settings
    )

    seed_cell(database, state="handoff_required")
    bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    lead_seater = seater(
        bindings,
        port,
        worker_generations=lambda cell_id: 1,
        replacement_packages=preview,
        replacement_package_materializer=materialize,
    )
    classic_command = f"claude --resume {SESSION_2} {SKIP_PERMISSIONS_FLAG}"

    lead_seater.preflight_resume_command(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    staged = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    assert staged is not None
    frozen_b = FrozenReplacementPackages(database).get("cell-demo", SESSION_2)
    assert frozen_b is not None
    b_hash = frozen_b.content_hash

    # The replacement's own acknowledgement is now durable -- the
    # staged seat is provably LAUNCHED, exactly as a real rotation's
    # ``prepare_takeover`` would leave it before ``cells.rotate``
    # commits.
    stage_takeover_permit(database)

    # Live configuration changes to C while the replacement is already
    # staged and running B.
    live_settings[0] = settings_c

    with pytest.raises(ReplacementPackageDrift):
        lead_seater.preflight_resume_command(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION_2,
            profile_alias="max-a",
            classic_command=classic_command,
        )

    # B's frozen identity and its running seat are completely
    # untouched by the refused preflight.
    still_frozen = FrozenReplacementPackages(database).get("cell-demo", SESSION_2)
    assert still_frozen is not None
    assert still_frozen.content_hash == b_hash
    still_staged = bindings.lead_seat_for("cell-demo", SESSION_2)
    assert still_staged is not None
    assert still_staged.binding_id == staged.binding_id

    # B was durably materialized/stored at staging -- so it is
    # provably bindable, exactly as ``_finalize_transfer`` must prove
    # before treating the takeover as complete.
    binder = SeatPackageBinder(
        store, settings=settings_b, prompt_resolver=resolve_prompt_file
    )
    bound = binder.bind_seat(
        "cell-demo", 2, "demo", "implementer", content_hash=b_hash
    )
    assert bound is not None
    assert bound.content_hash == b_hash

    # C was never stored -- attempting to bind it (as the refused
    # preflight would have frozen, had it been allowed) is refused
    # loudly rather than silently binding an unproven package.
    c_binder = SeatPackageBinder(
        store, settings=settings_c, prompt_resolver=resolve_prompt_file
    )
    c_preview = c_binder.preview_snapshot("demo", "implementer")
    assert c_preview is not None
    with pytest.raises(FrozenPackageNotStored):
        binder.bind_seat(
            "cell-demo",
            3,
            "demo",
            "implementer",
            content_hash=c_preview.content_hash,
        )


@pytest.mark.asyncio
async def test_staged_provider_session_receipt_names_the_replacement_not_incumbent(
    database: Database,
    bindings: CmuxSurfaceBindings,
    provider_sessions: ProviderSessionReceipts,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """INFRA-302 packet 5 (required test 2): with no drift, a genuine
    staged replacement provider session must never be attributed to
    the cell's still-active INCUMBENT generation -- it is filed under
    the dedicated staged-takeover aggregate at staging time, and
    ``ProviderSessionReceipts.reattribute_staged`` (the call
    ``ProjectCellService._finalize_transfer`` must make once the
    transfer's worker-binding swap commits) carries it onto the
    replacement's own committed generation, where the package binding
    lands too."""

    from hermes_orchestrator.launch_packages import (
        FrozenReplacementPackages,
        LaunchPackageMaterializer,
    )
    from hermes_orchestrator.role_packages import RolePackageStore
    from hermes_orchestrator.runtime import resolve_prompt_file
    from hermes_orchestrator.seat_packages import SeatPackageBinder

    store = RolePackageStore(database)
    settings_incumbent = _variant_settings(
        tmp_path_factory, prompt_text="# lead\n\nIncumbent.\n", model="model-a"
    )
    settings_b = _variant_settings(
        tmp_path_factory, prompt_text="# lead\n\nPackage B.\n", model="model-b"
    )
    materializer = LaunchPackageMaterializer(
        store, root=settings_incumbent.state_dir / "packages"
    )
    incumbent_binder = SeatPackageBinder(
        store, settings=settings_incumbent, prompt_resolver=resolve_prompt_file
    )
    incumbent_bound = incumbent_binder.bind_seat("cell-demo", 1, "demo", "implementer")
    assert incumbent_bound is not None

    live_settings = [settings_b]
    preview, materialize = _real_replacement_collaborators(
        store, materializer, live_settings
    )

    bind_demo_lead(bindings)
    port = FakePort(next_refs=[FRESH])
    lead_seater = seater(
        bindings,
        port,
        channel_launch=FakeChannelLaunch(
            config=Path(f"/state/channels/{SESSION_2}.mcp.json")
        ),
        channel_trust=FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
        launch_packages=lambda seat_id, generation, m=materializer: m.for_seat(
            seat_id, generation
        ),
        worker_generations=lambda cell_id: 1,
        provider_sessions=provider_sessions,
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        session_acknowledger=_classic_acknowledger(
            "11111111-2222-4333-8444-555555555555"
        ),
        replacement_packages=preview,
        replacement_package_materializer=materialize,
    )
    classic_command = f"claude --resume {SESSION_2} {SKIP_PERMISSIONS_FLAG}"

    lead_seater.preflight_resume_command(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    frozen = FrozenReplacementPackages(database).get("cell-demo", SESSION_2)
    assert frozen is not None
    b_hash = frozen.content_hash

    staged = await lead_seater.stage(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_2,
        profile_alias="max-a",
        classic_command=classic_command,
    )
    assert staged is not None

    # The incumbent's own generation (1) names no receipt at all for
    # the staged replacement session -- the exact misattribution
    # packet 5 found live.
    assert provider_sessions.for_seat("cell-demo", 1) == []

    reattributed = provider_sessions.reattribute_staged(
        cell_id="cell-demo", session_id=SESSION_2, generation=2
    )
    assert reattributed is not None
    assert reattributed.content_hash == b_hash
    assert reattributed.model == "model-b"
    assert reattributed.session_ref == "11111111-2222-4333-8444-555555555555"

    [receipt] = provider_sessions.for_seat("cell-demo", 2)
    assert receipt.content_hash == b_hash
    assert receipt.model == "model-b"
    assert receipt.seat_id == "cell-demo"
    assert receipt.generation == 2
    # Still nothing under the incumbent's generation.
    assert provider_sessions.for_seat("cell-demo", 1) == []

    # The package binding for the exact same committed generation
    # names the identical replacement identity.
    bound = SeatPackageBinder(
        store, settings=settings_b, prompt_resolver=resolve_prompt_file
    ).bind_seat("cell-demo", 2, "demo", "implementer", content_hash=b_hash)
    assert bound is not None
    assert bound.content_hash == b_hash
    assert bound.generation == 2

    # A retried transfer's reattribution is idempotent -- no
    # duplicate receipt.
    again = provider_sessions.reattribute_staged(
        cell_id="cell-demo", session_id=SESSION_2, generation=2
    )
    assert again is not None
    assert again.event_id == reattributed.event_id
    assert len(provider_sessions.for_seat("cell-demo", 2)) == 1


@pytest.mark.asyncio
async def test_lead_seater_stage_with_no_active_incumbent_seats_directly(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort(next_refs=[LEAD])
    lead_seater = seater(bindings, port)

    staged = await lead_seater.stage(**demo_seat())

    assert staged is not None
    assert staged.state == "active"


@pytest.mark.asyncio
async def test_close_retired_closes_by_exact_workspace_and_marks_closed(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    incumbent = bind_demo_lead(bindings)
    port = FakePort(live={LEAD})
    lead_seater = seater(bindings, port)

    closed = await lead_seater.close_retired(incumbent)

    assert closed is True
    assert port.closed == [LEAD.workspace_uuid]
    assert bindings.get(incumbent.binding_id).state == "closed"


@pytest.mark.asyncio
async def test_close_retired_leaves_the_row_residual_on_a_cmux_error(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    incumbent = bind_demo_lead(bindings)
    port = FakePort(
        live={LEAD},
        fail={"close_workspace": CmuxUnavailable("cmux command timed out")},
    )
    lead_seater = seater(bindings, port)
    bindings.mark_residual(incumbent.binding_id, reason="takeover_close_pending")

    closed = await lead_seater.close_retired(bindings.get(incumbent.binding_id))

    assert closed is False
    assert bindings.get(incumbent.binding_id).state == "residual"
    # Correction eebec598: the denial is journaled with the sweep's
    # shared numbered receipt, so the latest reason names the blocker.
    assert (
        bindings.latest_reason(incumbent.binding_id)
        == "retired_surface_close_failed:1"
    )


@pytest.mark.asyncio
async def test_close_retired_holds_a_staged_draft_pending_then_closes_once_cleared(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-281 correction (packet 3): a retiring incumbent pane still
    showing a staged, unsubmitted operator draft is never closed out
    from under it -- the close stays pending (the binding stays
    'residual', exactly like an unconfirmed cmux close) and the draft
    itself is left completely untouched on the pane. Once the draft
    clears, a replayed close completes normally."""

    incumbent = bind_demo_lead(bindings)
    bindings.mark_residual(incumbent.binding_id, reason="takeover_close_pending")
    port = FakePort(live={LEAD}, screen="❯ still typing a reply\n")  # noqa: RUF001
    lead_seater = seater(bindings, port)

    closed = await lead_seater.close_retired(bindings.get(incumbent.binding_id))

    assert closed is False
    assert port.closed == []
    assert bindings.get(incumbent.binding_id).state == "residual"
    assert bindings.latest_reason(incumbent.binding_id) == "takeover_draft_pending"
    # The draft hold's own journal entry never hides the retired
    # incumbent from the takeover close-out read (packet 2), so
    # incumbent_close_pending stays True and the rerun keeps retrying.
    residual = bindings.takeover_residual_for_cell("cell-demo")
    assert [binding.binding_id for binding in residual] == [incumbent.binding_id]

    port.screen = ""
    closed_again = await lead_seater.close_retired(bindings.get(incumbent.binding_id))

    assert closed_again is True
    assert port.closed == [LEAD.workspace_uuid]
    assert bindings.get(incumbent.binding_id).state == "closed"


@pytest.mark.asyncio
async def test_close_retired_closes_when_the_workspace_is_gone_on_read(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Correction eebec598 follow-up: a read failure proven by cmux's own
    live-workspace listing to mean "workspace gone" is not a draft hold;
    ``close_retired`` proceeds with the close."""

    incumbent = bind_demo_lead(bindings)
    bindings.mark_residual(incumbent.binding_id, reason="takeover_close_pending")
    port = FakePort(
        live=set(), fail={"read_screen": CmuxUnavailable("no such surface")}
    )
    lead_seater = seater(bindings, port)

    closed = await lead_seater.close_retired(bindings.get(incumbent.binding_id))

    assert closed is True
    assert port.closed == [LEAD.workspace_uuid]
    assert bindings.get(incumbent.binding_id).state == "closed"


@pytest.mark.asyncio
async def test_reboot_rebinds_active_surviving_surface_before_replacement(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    entry = trust_package(tmp_path)
    capture_trust_anchor(database, entry)
    seed_cell(database)
    original = bind_demo_lead(bindings)
    port = FakePort(live={REBOOTED_WORKSPACE})
    report = await restoring_reconciler(
        bindings, port, worker_alive=lambda _session: True
    ).reconcile()
    active = bindings.active_lead("cell-demo")
    assert active.binding_id == original.binding_id
    assert active.ref == REBOOTED_WORKSPACE
    assert active.generation == original.generation
    assert report.completed
    assert port.created == []
    assert bindings.pending_intents() == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "history",
        "missing",
        "empty",
        "foreign_profile",
        "unmanaged",
        "ambiguous",
        "uppercase",
    ],
)
async def test_restaged_session_resumes_only_its_recorded_history(
    database, bindings, tmp_path, case
):
    from hermes_orchestrator.managed_launches import record_managed_launch

    stored_session = (
        "abcdefab-cdef-4abc-8def-abcdefabcdef" if case == "uppercase" else SESSION_2
    )
    session = stored_session.upper() if case == "uppercase" else stored_session
    old = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=stored_session,
        profile_alias="max-a",
        ref=LEAD,
    )
    if case != "unmanaged":
        record_managed_launch(
            database,
            cell_id="cell-demo",
            session_id=stored_session,
            generation=old.generation,
            settings_sha256=None,
            env={},
        )
    bindings.mark_closed(old.binding_id, reason="retired_surface_swept")
    config = tmp_path / "profile"
    if case != "missing":
        root = tmp_path / "foreign" if case == "foreign_profile" else config
        transcript = root / "projects" / "project" / f"{stored_session}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("" if case == "empty" else "{}\n")
        if case == "ambiguous":
            other = config / "projects" / "other" / f"{stored_session}.jsonl"
            other.parent.mkdir(parents=True)
            other.write_text("{}\n")
    port = FakePort(next_refs=[FRESH])
    owner = seater(bindings, port, profiles={"max-a": config})
    kwargs = dict(
        project_key="demo",
        cell_id="cell-demo",
        session_id=session,
        profile_alias="max-a",
        classic_command=f"claude --session-id {session} {SKIP_PERMISSIONS_FLAG}",
    )
    if case in ("ambiguous", "unmanaged"):
        with pytest.raises(CmuxBindingConflict):
            await owner.stage(**kwargs)
        assert port.created == []
    else:
        await owner.stage(**kwargs)
        flag = "--resume" if case in ("history", "uppercase") else "--session-id"
        assert (
            port.created[-1]["command"]
            == f"claude {flag} {session} {SKIP_PERMISSIONS_FLAG}"
        )


# --------------------------------------------------------------------------
# INFRA-370: CmuxAdoptionBarrier (the production account_switch.
# AdoptionBarrierPort) -- auth_status/bounded_inference.
#
# 2026-09-17 correction (operator live-test finding): the original
# one-shot "send the fixed probe, then immediately read the last non-
# blank line" round trip misclassified a real pane whose screen
# legitimately ends with UI footer/status chrome below stale,
# pre-existing cap text, with a staged operator draft in the composer.
# bounded_inference now: (1) snapshots the screen BEFORE sending
# anything and refuses to probe at all when the composer already holds
# a staged draft (never submits it); (2) otherwise sends one per-call,
# nonce-correlated probe and polls (bounded, both counts and the sleep
# itself injectable) for a FRESH reply; (3) classifies only the screen
# DELTA against the pre-probe snapshot, so stale content -- a cap
# banner or anything else -- already on screen before the probe can
# never be mistaken for a fresh outcome; (4) exhausting the poll bound
# without a positive delta classification is "ambiguous", the
# fail-closed default.
# --------------------------------------------------------------------------


class FakeAuthStatusCommand:
    """A non-secret ``profiles.JsonCommand`` double for
    ``CmuxAdoptionBarrier.auth_status``."""

    def __init__(self, result: dict[str, object]) -> None:
        self._result = result
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def run_json(self, command: list[str], env: dict[str, str]) -> dict[str, object]:
        self.calls.append((command, env))
        return self._result


def test_cmux_adoption_barrier_auth_status_reads_the_json_command() -> None:
    command = FakeAuthStatusCommand(
        {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "max",
        }
    )
    barrier = CmuxAdoptionBarrier(FakePort(), command=command)

    status = barrier.auth_status({"CLAUDE_CONFIG_DIR": "/tmp/profile"})

    assert status.healthy is True
    assert command.calls == [
        (["claude", "auth", "status", "--json"], {"CLAUDE_CONFIG_DIR": "/tmp/profile"})
    ]


def test_cmux_adoption_barrier_auth_status_unhealthy_when_not_first_party() -> None:
    command = FakeAuthStatusCommand(
        {"loggedIn": True, "authMethod": "third_party", "apiProvider": "bedrock"}
    )
    barrier = CmuxAdoptionBarrier(FakePort(), command=command)

    status = barrier.auth_status({})

    assert status.healthy is False


@dataclass
class FakePaneInputOwnership:
    """A test ``cmux.PaneInputOwnership`` double (Sol correction
    f53b8ff7 packet 2): grants a token per ``acquire`` (or none when
    ``grant`` is False) and records every release. It only CLAIMS
    exclusivity -- exactly why production wires no such port."""

    grant: bool = True
    granted: list[PaneInputToken] = field(default_factory=list)
    released: list[PaneInputToken] = field(default_factory=list)
    order: list[str] | None = None

    async def acquire(self, ref: CmuxSurfaceRef) -> PaneInputToken | None:
        if self.order is not None:
            self.order.append("acquire")
        if not self.grant:
            return None
        token = PaneInputToken(ref=ref, token_id=f"grant-{len(self.granted) + 1}")
        self.granted.append(token)
        return token

    async def release(self, token: PaneInputToken) -> None:
        if self.order is not None:
            self.order.append("release")
        self.released.append(token)


_ADOPTION_NONCE = "0123456789ab"
_ADOPTION_FRESH_REPLY = f"{ADOPTION_PROBE_REPLY}-{_ADOPTION_NONCE}"

_STALE_CAP_AND_FOOTER_SCREEN = "\n".join(
    [
        "You've reached your Fable limit.",
        "",
        "\u276f ",  # the empty live composer -- no staged draft
        "────────────",
        "? for shortcuts",
    ]
)


class _SleepRecorder:
    """A fake, injectable ``bounded_inference`` poll sleep that
    records every call instead of actually waiting."""

    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _fixed_nonce_factory(nonce: str) -> Callable[[], str]:
    return lambda: nonce


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_healthy_on_third_poll() -> (
    None
):
    """Requirement (a): stale cap text above the prompt/footer, with a
    fresh nonce-correlated reply that only shows up on the third poll,
    classifies "healthy" -- the stale cap is excluded from every delta
    by construction and never counts against it."""

    fresh_screen = "\n".join(
        [
            "You've reached your Fable limit.",
            "",
            _ADOPTION_FRESH_REPLY,
            "",
            "\u276f ",
            "────────────",
            "? for shortcuts",
        ]
    )
    port = SequencedScreenPort(
        screen_sequence=[
            _STALE_CAP_AND_FOOTER_SCREEN,  # pre-probe snapshot
            _STALE_CAP_AND_FOOTER_SCREEN,  # atomic send-if-empty recheck
            _STALE_CAP_AND_FOOTER_SCREEN,  # poll 1: nothing fresh yet
            _STALE_CAP_AND_FOOTER_SCREEN,  # poll 2: nothing fresh yet
            fresh_screen,  # poll 3: the correlated reply lands
        ]
    )
    sleep = _SleepRecorder()
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
        probe_poll_attempts=3,
        probe_poll_interval=0.25,
        sleep=sleep,
        nonce_factory=_fixed_nonce_factory(_ADOPTION_NONCE),
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "healthy"
    # Exactly one send, despite the extra atomic-recheck read.
    assert port.probed == [LEAD]
    assert port.probe_nonces == [_ADOPTION_NONCE]
    assert port.screen_reads == 5
    assert sleep.calls == [0.25, 0.25]


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_stale_cap_never_capped() -> (
    None
):
    """Requirement (b): stale cap text with no fresh reply anywhere
    within the poll bound is "ambiguous" -- never "capped", because the
    cap text never appears in any delta."""

    port = SequencedScreenPort(
        screen_sequence=[_STALE_CAP_AND_FOOTER_SCREEN] * 5
    )
    sleep = _SleepRecorder()
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
        probe_poll_attempts=3,
        probe_poll_interval=0.1,
        sleep=sleep,
        nonce_factory=_fixed_nonce_factory(_ADOPTION_NONCE),
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "ambiguous"
    # +1 read for the atomic send-if-empty recheck.
    assert port.screen_reads == 5
    assert sleep.calls == [0.1, 0.1]


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_fresh_cap_in_delta_is_capped() -> (  # noqa: E501
    None
):
    """Requirement (c): a cap message that is genuinely new -- present
    only in the post-probe delta, never in the pre-probe snapshot --
    classifies "capped"."""

    pre_screen = "\n".join(["Hello, still working.", "", "\u276f ", "? for shortcuts"])
    post_screen = "\n".join(
        [
            "Hello, still working.",
            "",
            "You've reached your Fable limit.",
            "",
            "\u276f ",
            "? for shortcuts",
        ]
    )
    port = SequencedScreenPort(
        screen_sequence=[pre_screen, pre_screen, post_screen]
    )
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
        probe_poll_attempts=1,
        nonce_factory=_fixed_nonce_factory(_ADOPTION_NONCE),
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "capped"
    # pre-probe read, atomic send-if-empty recheck, then the one poll.
    assert port.screen_reads == 3


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_staged_draft_refuses_to_probe() -> (  # noqa: E501
    None
):
    """Requirement (d): a non-empty staged draft in the pre-probe
    composer line refuses to probe at all -- no probe is sent (which
    would submit the draft via its trailing Return), and the draft is
    left exactly as it was."""

    port = FakePort()
    port.screen = "\n".join(
        [
            "You've reached your Fable limit.",
            "",
            "\u276f please don't lose this draft",
            "? for shortcuts",
        ]
    )
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "ambiguous"
    assert port.probed == []
    assert port.probe_nonces == []
    assert port.screen_reads == 1


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_footer_only_redraw_is_ambiguous() -> (  # noqa: E501
    None
):
    """Requirement (e): the pane's only change after the probe is
    footer/status chrome (no real content delta at all) -- stays
    "ambiguous", never fabricates "healthy"."""

    pre_screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    footer_redraw = "\n".join(
        ["Hello there.", "", "\u276f ", "⏵⏵ auto-accept edits on"]
    )
    port = SequencedScreenPort(screen_sequence=[pre_screen, footer_redraw])
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
        probe_poll_attempts=2,
        probe_poll_interval=0.0,
        nonce_factory=_fixed_nonce_factory(_ADOPTION_NONCE),
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "ambiguous"


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_reply_not_trailing_is_ambiguous() -> (  # noqa: E501
    None
):
    # A fresh reply that is NOT the delta's trailing content line (some
    # other new content follows it) is never trusted -- correlation
    # requires the exact trailing line, matching the pre-existing
    # ``_trailing_content_line`` contract.
    pre_screen = "\n".join(["Hello.", "", "\u276f ", "? for shortcuts"])
    post_screen = "\n".join(
        [
            "Hello.",
            "",
            _ADOPTION_FRESH_REPLY,
            "and one more new line after it",
            "",
            "\u276f ",
            "? for shortcuts",
        ]
    )
    port = SequencedScreenPort(screen_sequence=[pre_screen, post_screen])
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
        probe_poll_attempts=1,
        nonce_factory=_fixed_nonce_factory(_ADOPTION_NONCE),
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "ambiguous"


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_probe_nonce_is_bounded_and_fresh() -> (  # noqa: E501
    None
):
    """Requirement (f): the probe sent carries a nonce matching the
    closed format and nothing else user-controlled, and a fresh nonce
    is drawn for every call (the default factory), so one call's
    correlated reply can never be mistaken for another's."""

    port = FakePort()
    port.screen = "no cap, no reply, ordinary text"
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
        probe_poll_attempts=1,
    )

    await barrier.bounded_inference(LEAD)
    await barrier.bounded_inference(LEAD)

    assert len(port.probe_nonces) == 2
    first_nonce, second_nonce = port.probe_nonces
    assert first_nonce != second_nonce
    for nonce in port.probe_nonces:
        assert ADOPTION_PROBE_NONCE_PATTERN.fullmatch(nonce) is not None


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_probe_precedes_the_read() -> (
    None
):
    # The probe must be sent before the pane is polled, never after --
    # otherwise a "healthy" classification could not be a fresh reply.
    order: list[str] = []

    class OrderedPort(FakePort):
        async def send_adoption_probe(self, ref: CmuxSurfaceRef, nonce: str) -> None:
            order.append("probe")
            await super().send_adoption_probe(ref, nonce)

        async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
            order.append("read")
            return await super().read_screen(ref, lines=lines)

    port = OrderedPort()
    port.screen = "no cap and no reply either"
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
        probe_poll_attempts=1,
        nonce_factory=_fixed_nonce_factory(_ADOPTION_NONCE),
    )

    await barrier.bounded_inference(LEAD)

    # One read for the pre-probe snapshot, one more for the atomic
    # send-if-empty recheck, then the probe, then one more read to look
    # for the fresh reply.
    assert order == ["read", "read", "probe", "read"]


def test_cmux_adoption_barrier_wait_for_cache_blocks_real_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hermes_orchestrator import account_switch

    calls: list[float] = []
    monkeypatch.setattr(account_switch.time, "sleep", calls.append)
    barrier = CmuxAdoptionBarrier(FakePort(), command=FakeAuthStatusCommand({}))

    barrier.wait_for_cache(5.0)

    assert calls == [5.0]


# ---------------------------------------------------------------------------
# INFRA-370 correction (2026-09-17 operator live-test finding, defect 1),
# corrected again by Sol f53b8ff7 packet 2: ``send_adoption_probe_if_empty``
# is two cmux round trips and NOT atomic. The barrier sends it only while
# holding a ``PaneInputToken`` from an injected ownership port; the
# adapter's own recheck immediately before the send is defense in depth
# under that token, never the guarantee itself.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_draft_after_pre_read_is_never_sent() -> (  # noqa: E501
    None
):
    """A draft that lands in the composer AFTER ``bounded_inference``'s
    own pre-probe read (but before the send) is caught by
    ``send_adoption_probe_if_empty``'s own fresh recheck: no probe text
    and no Return reach the pane, and the draft is left untouched."""

    empty_screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    drafted_screen = "\n".join(
        ["Hello there.", "", "\u276f please don't lose this draft", "? for shortcuts"]
    )
    port = SequencedScreenPort(
        screen_sequence=[
            empty_screen,  # bounded_inference's own pre-probe snapshot
            drafted_screen,  # the atomic recheck, right before the send
        ]
    )
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
        probe_poll_attempts=1,
        nonce_factory=_fixed_nonce_factory(_ADOPTION_NONCE),
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "ambiguous"
    # Nothing was sent: no probe text, no Return.
    assert port.probed == []
    assert port.probe_nonces == []
    # The draft itself was never read back through a send -- the port
    # never received a send call at all, so it is unchanged by
    # construction of this fake; the production adapter's own guarantee
    # (see ``CmuxCliAdapter.send_adoption_probe_if_empty``) is that the
    # ``send`` subprocess -- the only thing that could alter the pane --
    # is never spawned when the recheck finds a draft.


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_healthy_path_sends_exactly_once() -> (  # noqa: E501
    None
):
    """The healthy path -- composer empty at both the pre-read and the
    atomic recheck -- still sends the probe exactly once."""

    empty_screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    fresh_screen = "\n".join(
        ["Hello there.", "", _ADOPTION_FRESH_REPLY, "", "\u276f ", "? for shortcuts"]
    )
    port = SequencedScreenPort(
        screen_sequence=[
            empty_screen,  # pre-probe snapshot
            empty_screen,  # atomic recheck: still empty
            fresh_screen,  # the one poll: the correlated reply lands
        ]
    )
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
        probe_poll_attempts=1,
        nonce_factory=_fixed_nonce_factory(_ADOPTION_NONCE),
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "healthy"
    assert len(port.probed) == 1
    assert port.probe_nonces == [_ADOPTION_NONCE]


# ---------------------------------------------------------------------------
# Sol correction f53b8ff7 packet 2: FAIL CLOSED without exclusive pane-
# input ownership. The production composition (``account_switch.
# _default_factory`` / ``response_watchdog.build_response_watchdog``)
# passes no ``input_ownership``; ``CmuxCliAdapter`` implements none.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_default_composition_never_reads_or_sends() -> (
    None
):
    """The production composition -- no ownership port -- answers the
    typed ``probe_unavailable`` and touches the pane not at all: no
    read, no probe, no Return."""

    port = FakePort()
    port.screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    barrier = CmuxAdoptionBarrier(port, command=FakeAuthStatusCommand({}))

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "probe_unavailable"
    assert port.screen_reads == 0
    assert port.probed == []
    assert port.probe_nonces == []
    assert port.ownership_tokens == []


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_ownership_declined_never_reads_or_sends() -> (
    None
):
    port = FakePort()
    port.screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    ownership = FakePaneInputOwnership(grant=False)
    barrier = CmuxAdoptionBarrier(
        port, command=FakeAuthStatusCommand({}), input_ownership=ownership
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "probe_unavailable"
    assert port.screen_reads == 0
    assert port.probed == []
    assert ownership.granted == [] and ownership.released == []


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_holds_the_token_across_check_and_send_then_releases() -> (  # noqa: E501
    None
):
    """The token covers the WHOLE check-and-send interval -- acquired
    before the pre-probe snapshot, handed to the adapter's own recheck-
    then-send, released right after the send -- and the polls that
    follow run without it."""

    order: list[str] = []

    class OrderedPort(FakePort):
        async def send_adoption_probe(self, ref: CmuxSurfaceRef, nonce: str) -> None:
            order.append("probe")
            await super().send_adoption_probe(ref, nonce)

        async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
            order.append("read")
            return await super().read_screen(ref, lines=lines)

    port = OrderedPort()
    port.screen = "no cap and no reply either"
    ownership = FakePaneInputOwnership(order=order)
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=ownership,
        probe_poll_attempts=1,
        nonce_factory=_fixed_nonce_factory(_ADOPTION_NONCE),
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "ambiguous"
    assert order == ["acquire", "read", "read", "probe", "release", "read"]
    assert len(ownership.granted) == 1
    assert ownership.released == ownership.granted
    assert port.ownership_tokens == ownership.granted
    assert ownership.granted[0].ref == LEAD


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_releases_the_token_on_the_draft_bail() -> None:
    port = FakePort()
    port.screen = "\n".join(
        ["Hello there.", "", "\u276f please don't lose this draft", "? for shortcuts"]
    )
    ownership = FakePaneInputOwnership()
    barrier = CmuxAdoptionBarrier(
        port, command=FakeAuthStatusCommand({}), input_ownership=ownership
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "ambiguous"
    assert port.probed == []
    assert len(ownership.granted) == 1
    assert ownership.released == ownership.granted


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_releases_the_token_when_the_deadline_expires() -> (
    None
):
    port = SlowPort(delay=5.0)
    ownership = FakePaneInputOwnership()
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=ownership,
        probe_poll_attempts=3,
    )

    outcome = await barrier.bounded_inference(LEAD, deadline=Deadline(0.05))

    assert outcome == "ambiguous"
    assert port.probed == []
    assert len(ownership.granted) == 1
    assert ownership.released == ownership.granted


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_adapter_probe_unavailable_is_typed_through() -> (
    None
):
    """An adapter that itself fails closed (answers ``probe_unavailable``
    even under a token) yields the same typed outcome, and the token is
    still released."""

    class ClosedPort(FakePort):
        async def send_adoption_probe_if_empty(
            self,
            ref: CmuxSurfaceRef,
            nonce: str,
            *,
            ownership: PaneInputToken | None,
            lines: int = 40,
        ) -> str:
            return "probe_unavailable"

    port = ClosedPort()
    port.screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    ownership = FakePaneInputOwnership()
    barrier = CmuxAdoptionBarrier(
        port, command=FakeAuthStatusCommand({}), input_ownership=ownership
    )

    outcome = await barrier.bounded_inference(LEAD)

    assert outcome == "probe_unavailable"
    assert port.probed == []
    assert ownership.released == ownership.granted


# ---------------------------------------------------------------------------
# INFRA-370 correction (2026-09-17 operator live-test finding, defect 2):
# ONE shared, monotonic, end-to-end deadline across every read/send/poll,
# never blocking the event loop.
# ---------------------------------------------------------------------------


@dataclass
class SlowPort(FakePort):
    """A FakePort whose ``read_screen`` never returns before ``delay``
    seconds -- via ``asyncio.sleep``, never ``time.sleep`` -- so it is
    a shared :class:`Deadline`'s own remaining-budget cutoff
    (``asyncio.wait_for`` inside :meth:`Deadline.run`) that ends the
    wait, never the port finishing early on its own."""

    delay: float = 5.0

    async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
        await asyncio.sleep(self.delay)
        return await super().read_screen(ref, lines=lines)


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_deadline_exhausted_is_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A short shared ``Deadline`` against a slow port: bounded_inference
    never returns "healthy"/"capped" on a budget it could not finish
    checking, and total elapsed time never runs away to the port's own
    (much longer) delay -- ``Deadline.run`` cuts the slow read off at
    the remaining budget."""

    def _forbidden_sleep(_seconds: float) -> None:
        raise AssertionError(
            "bounded_inference must never call time.sleep -- it would "
            "block the daemon event loop"
        )

    monkeypatch.setattr(time, "sleep", _forbidden_sleep)

    port = SlowPort(delay=5.0)
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
        probe_poll_attempts=3,
    )
    budget = Deadline(0.05)

    started = time.monotonic()
    outcome = await barrier.bounded_inference(LEAD, deadline=budget)
    elapsed = time.monotonic() - started

    assert outcome == "ambiguous"
    # Bounded well under the port's 5s delay -- the deadline, not the
    # port, ended the wait.
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_cmux_adoption_barrier_bounded_inference_never_blocks_the_event_loop() -> (  # noqa: E501
    None
):
    """A concurrent heartbeat task keeps making progress while
    ``bounded_inference`` is in flight against a slow port under a
    short deadline -- proving control is yielded back to the event
    loop rather than blocked on a synchronous sleep."""

    port = SlowPort(delay=5.0)
    barrier = CmuxAdoptionBarrier(
        port,
        command=FakeAuthStatusCommand({}),
        input_ownership=FakePaneInputOwnership(),
        probe_poll_attempts=3,
    )
    budget = Deadline(0.05)
    heartbeats = 0

    async def _heartbeat() -> None:
        nonlocal heartbeats
        while True:
            await asyncio.sleep(0.01)
            heartbeats += 1

    heartbeat_task = asyncio.create_task(_heartbeat())
    try:
        outcome = await barrier.bounded_inference(LEAD, deadline=budget)
    finally:
        heartbeat_task.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat_task

    assert outcome == "ambiguous"
    assert heartbeats > 0


def test_deadline_remaining_never_goes_negative() -> None:
    import itertools

    clock = itertools.chain([0.0], itertools.repeat(10.0))
    deadline = Deadline(1.0, clock=lambda: next(clock))

    assert deadline.remaining() == 0.0
    assert deadline.expired is True


@pytest.mark.asyncio
async def test_deadline_sleep_never_exceeds_the_remaining_budget() -> None:
    clock_value = [0.0]

    def clock() -> float:
        return clock_value[0]

    async def fake_sleep(seconds: float) -> None:
        clock_value[0] += seconds

    deadline = Deadline(1.0, clock=clock)

    await deadline.sleep(0.4, sleep=fake_sleep)
    assert clock_value[0] == 0.4
    # Asking for more than what remains sleeps only the remainder.
    await deadline.sleep(2.0, sleep=fake_sleep)
    assert clock_value[0] == 1.0
    assert deadline.expired is True
    # Already exhausted: no further sleep call at all.
    await deadline.sleep(1.0, sleep=fake_sleep)
    assert clock_value[0] == 1.0


@pytest.mark.asyncio
async def test_deadline_run_raises_when_already_exhausted() -> None:
    from hermes_orchestrator.cmux_surfaces import DeadlineExpired

    deadline = Deadline(0.0, clock=lambda: 0.0)
    called = False

    async def _never() -> str:
        nonlocal called
        called = True
        return "unreachable"

    with pytest.raises(DeadlineExpired):
        await deadline.run(_never)

    # The factory is never even called once the budget is spent -- no
    # coroutine is created (and left dangling) for nothing.
    assert called is False


@pytest.mark.asyncio
async def test_deadline_run_cuts_off_a_slow_awaitable() -> None:
    from hermes_orchestrator.cmux_surfaces import DeadlineExpired

    deadline = Deadline(0.02)

    async def _slow() -> str:
        await asyncio.sleep(5.0)
        return "too late"

    with pytest.raises(DeadlineExpired):
        await deadline.run(_slow)


# --------------------------------------------------------------------
# INFRA-579 S4: the binary-path migration. Live evidence (2026-09-27,
# INFRA-579-S4-evidence): every trusted template spells the Claude
# binary as its absolute install path, while managed launches spell it
# either bare (``env ... claude --resume``) or absolute. The matcher
# compares the process argv (psutil cmdline -- ``env``'s VAR=value
# prefix is never in it), so only argv[0]'s spelling differs. The
# migration is honored ONLY by the anchor carry-forwards (rebind /
# adopt), ONLY for a proven managed launch, and ONLY when both
# spellings resolve -- through the managed executable resolver's
# code-owned search path -- to the same real file. The stored baseline
# is the live argv, keeping its own spelling, so the strict gate that
# runs next compares equal.
# --------------------------------------------------------------------

_PACKAGE_PROMPT = f"/state/packages/{'f' * 64}/instructions.md"
SESSION_3 = "66666666-6666-4666-8666-666666666666"
SESSION_4 = "44444444-4444-4444-8444-444444444444"
FOURTH = CmuxSurfaceRef(
    workspace_uuid="12121212-1212-4121-8121-121212121212",
    surface_uuid="12121212-1212-4121-8121-343434343434",
)


@pytest.fixture
def claude_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``~/.local/bin/claude`` laid out as the native installer does --
    a symlink to a versioned binary -- with that bin dir alone on the
    code-owned managed search path, so a bare ``claude`` resolves to the
    same real file."""

    versions = tmp_path / "home" / ".local" / "share" / "claude" / "versions"
    versions.mkdir(parents=True)
    binary = versions / "2.1.283"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    bin_dir = tmp_path / "home" / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    link = bin_dir / "claude"
    link.symlink_to(binary)
    monkeypatch.setattr(process_identity, "MANAGED_SEARCH_PATH", str(bin_dir))
    return link


def _evidence_argv(
    binary: str,
    selector: str,
    session: str,
    *,
    server: str = "server:harness-control",
) -> list[str]:
    """The evidence's launch composition (0c257ebc / f618fc9c shape)."""

    return [
        binary,
        selector,
        session,
        SKIP_PERMISSIONS_FLAG,
        "--model",
        "opus",
        "--append-system-prompt-file",
        _PACKAGE_PROMPT,
        "--mcp-config",
        f"/state/channels/{session}.mcp.json",
        "--dangerously-load-development-channels",
        server,
    ]


def _capture_demo_anchor(
    database: Database, entry: Path, template: list[str], *, session: str = SESSION
) -> object:
    return ChannelTrustAnchors(database, events=EventStore(database)).capture(
        cell_id="cell-demo",
        profile_alias="max-a",
        entry_path=entry,
        package_root=entry.parents[2],
        channel_entry="server:harness-control",
        launch_argv_template=template,
        workspace_uuid=LEAD.workspace_uuid,
        surface_uuid=LEAD.surface_uuid,
        session_id=session,
        prompt_pattern=APPROVED_PROMPT_PATTERN,
    )


def _prove_managed(database: Database, binding: object, *, managed: bool) -> None:
    from hermes_orchestrator.managed_launches import record_managed_launch

    record_managed_launch(
        database,
        cell_id=str(binding.cell_id),
        session_id=str(binding.session_id),
        generation=binding.generation,
        settings_sha256="a" * 64,
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"} if managed else {},
    )


async def _rotate(
    database: Database,
    bindings: CmuxSurfaceBindings,
    entry: Path,
    live_argv: list[str],
    *,
    managed: bool = True,
    session: str = SESSION_2,
    ref: CmuxSurfaceRef = FRESH,
) -> tuple[TrustVerdict | None, FakePort]:
    # A rotation retires the previous seat's binding before seating the
    # replacement; the first rotation has none (the anchor was captured
    # directly).
    previous = bindings.active_lead("cell-demo")
    if previous is not None:
        bindings.mark_closed(previous.binding_id, reason="lead_rotated")
    binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=session,
        profile_alias="max-a",
        ref=ref,
    )
    _prove_managed(database, binding, managed=managed)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
    confirmer = trust_confirmer(database, port, entry, control=control, argv=live_argv)
    return await confirmer.confirm_seat(binding), port


def _rebound_payloads(database: Database) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'channel_trust_anchor.rebound' ORDER BY rowid ASC"
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selector", "server"),
    [
        # af455996: --session-id template, pre-INFRA-394 server name.
        ("--session-id", "server:hermes-control"),
        # 0c257ebc (24 Sep capture): --resume template, harness-control.
        ("--resume", "server:harness-control"),
    ],
)
async def test_managed_rotation_migrates_the_absolute_binary_template_to_a_bare_launch(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    claude_install: Path,
    selector: str,
    server: str,
) -> None:
    seed_cell(database)
    entry = trust_package(tmp_path)
    template = _evidence_argv(str(claude_install), selector, SESSION, server=server)
    predecessor = _capture_demo_anchor(database, entry, template)
    live = _evidence_argv("claude", "--resume", SESSION_2)

    verdict, port = await _rotate(database, bindings, entry, live)

    assert verdict is not None and verdict.confirmed is True
    assert port.confirmed == [FRESH]
    assert control_operation_kinds(database) == [
        "channel.confirm_claimed",
        "channel.auto_confirmed",
    ]
    anchors = ChannelTrustAnchors(database, events=EventStore(database))
    successor = anchors.active_for_cell("cell-demo")
    assert successor is not None and successor.anchor_id != predecessor.anchor_id
    assert successor.session_id == SESSION_2
    # The successor persists the managed launch's own argv as baseline.
    assert successor.launch_argv_template == tuple(live)
    assert anchors.get(predecessor.anchor_id).state == "retired"
    [payload] = _rebound_payloads(database)
    assert payload["launch_template_match"] == "binary_path_canonicalized"
    assert payload["template_migrated"] is True


@pytest.mark.asyncio
async def test_managed_rotation_migrates_a_bare_binary_template_to_an_absolute_launch(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    claude_install: Path,
) -> None:
    """A bare baseline (0c257ebc launched bare on 22 and 26 Sep but
    absolute on 24 Sep) migrates to the absolute spelling of the same
    resolved binary, which becomes the stored baseline."""

    seed_cell(database)
    entry = trust_package(tmp_path)
    _capture_demo_anchor(database, entry, _evidence_argv("claude", "--resume", SESSION))
    live = _evidence_argv(str(claude_install), "--resume", SESSION_2)

    verdict, _port = await _rotate(database, bindings, entry, live)

    assert verdict is not None and verdict.confirmed is True
    successor = ChannelTrustAnchors(
        database, events=EventStore(database)
    ).active_for_cell("cell-demo")
    assert successor.launch_argv_template == tuple(live)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spellings", "matches"),
    [
        # Absolute at A, then bare, bare, absolute. B->C is exact, so C's
        # anchor carries B's template verbatim (it names B, not C) -- the
        # shape the removed stale-session check refused -- and C->D
        # absolute must still migrate.
        (
            ("bare", "bare", "absolute"),
            ("binary_path_canonicalized", "exact", "binary_path_canonicalized"),
        ),
        # The same after an exact first rotation: B's template names A,
        # and B->C bare migrates from it.
        (
            ("absolute", "bare", "bare"),
            ("exact", "binary_path_canonicalized", "exact"),
        ),
    ],
)
async def test_successive_managed_rotations_carry_the_binary_migration(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    claude_install: Path,
    spellings: tuple[str, ...],
    matches: tuple[str, ...],
) -> None:
    """Real successive rotations through ``confirm_seat``: exact
    rotations copy the predecessor template verbatim, so a later
    anchor's template legitimately names an earlier session; the strict
    matcher still forces every identity slot to the live session."""

    seed_cell(database)
    entry = trust_package(tmp_path)
    _capture_demo_anchor(
        database, entry, _evidence_argv(str(claude_install), "--resume", SESSION)
    )
    anchors = ChannelTrustAnchors(database, events=EventStore(database))
    steps = zip(
        spellings,
        (SESSION_2, SESSION_3, SESSION_4),
        (FRESH, THIRD, FOURTH),
        strict=True,
    )
    for spelling, session, ref in steps:
        binary = "claude" if spelling == "bare" else str(claude_install)
        live = _evidence_argv(binary, "--resume", session)

        verdict, port = await _rotate(
            database, bindings, entry, live, session=session, ref=ref
        )

        assert verdict is not None and verdict.confirmed is True, (spelling, session)
        assert port.confirmed == [ref]
        active = anchors.active_for_cell("cell-demo")
        assert active.session_id == session
    # Each step's baseline keeps the spelling of the last migrating
    # launch; an exact rotation copies the predecessor template.
    migrating = [
        s for s, m in zip(spellings, matches, strict=True) if m != "exact"
    ]
    final = migrating[-1] if migrating else "absolute"
    assert anchors.active_for_cell("cell-demo").launch_argv_template[0] == (
        "claude" if final == "bare" else str(claude_install)
    )
    assert [p["launch_template_match"] for p in _rebound_payloads(database)] == list(
        matches
    )
    assert "channel.rebind_refused" not in control_operation_kinds(database)


@pytest.mark.asyncio
@pytest.mark.parametrize("non_normalized_side", ["template", "live"])
async def test_binary_migration_refuses_a_non_normalized_absolute_spelling(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    claude_install: Path,
    non_normalized_side: str,
) -> None:
    """``/x/other/../bin/claude`` resolves to the same file but is not
    the canonical spelling this migration may carry; refuse."""

    (claude_install.parent.parent / "other").mkdir()
    detour = str(claude_install.parent.parent / "other" / ".." / "bin" / "claude")
    assert os.path.realpath(detour) == os.path.realpath(claude_install)
    seed_cell(database)
    entry = trust_package(tmp_path)
    if non_normalized_side == "template":
        template_binary, live_binary = detour, "claude"
    else:
        template_binary, live_binary = "claude", detour
    predecessor = _capture_demo_anchor(
        database, entry, _evidence_argv(template_binary, "--resume", SESSION)
    )

    verdict, port = await _rotate(
        database, bindings, entry, _evidence_argv(live_binary, "--resume", SESSION_2)
    )

    assert verdict is not None and verdict.confirmed is False
    assert port.confirmed == []
    assert "channel.rebind_refused" in control_operation_kinds(database)
    anchor = ChannelTrustAnchors(database, events=EventStore(database)).active_for_cell(
        "cell-demo"
    )
    assert anchor.anchor_id == predecessor.anchor_id


@pytest.mark.asyncio
@pytest.mark.parametrize("symlinked_side", ["template", "live"])
async def test_binary_migration_refuses_a_symlink_to_the_same_file_elsewhere(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    claude_install: Path,
    symlinked_side: str,
) -> None:
    """A symlink in another directory resolves to the same real file but
    is not the managed resolver's answer for ``claude``; storing it
    would pin a baseline the strict gate never re-resolves. Refuse."""

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = elsewhere / "claude"
    link.symlink_to(claude_install)
    assert os.path.realpath(link) == os.path.realpath(claude_install)
    seed_cell(database)
    entry = trust_package(tmp_path)
    if symlinked_side == "template":
        template_binary, live_binary = str(link), "claude"
    else:
        template_binary, live_binary = "claude", str(link)
    predecessor = _capture_demo_anchor(
        database, entry, _evidence_argv(template_binary, "--resume", SESSION)
    )

    verdict, port = await _rotate(
        database, bindings, entry, _evidence_argv(live_binary, "--resume", SESSION_2)
    )

    assert verdict is not None and verdict.confirmed is False
    assert port.confirmed == []
    assert "channel.rebind_refused" in control_operation_kinds(database)
    anchor = ChannelTrustAnchors(database, events=EventStore(database)).active_for_cell(
        "cell-demo"
    )
    assert anchor.anchor_id == predecessor.anchor_id


@pytest.mark.asyncio
async def test_binary_migration_without_a_managed_launch_proof_still_refuses(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    claude_install: Path,
) -> None:
    seed_cell(database)
    entry = trust_package(tmp_path)
    predecessor = _capture_demo_anchor(
        database, entry, _evidence_argv(str(claude_install), "--session-id", SESSION)
    )
    live = _evidence_argv("claude", "--resume", SESSION_2)

    verdict, port = await _rotate(database, bindings, entry, live, managed=False)

    assert verdict is not None and verdict.confirmed is False
    assert port.confirmed == []
    assert control_operation_kinds(database) == [
        "channel.rebind_refused",
        "channel.approval_required",
    ]
    anchor = ChannelTrustAnchors(database, events=EventStore(database)).active_for_cell(
        "cell-demo"
    )
    assert anchor.anchor_id == predecessor.anchor_id


def test_binary_migration_is_never_honored_outside_the_carry_forwards(
    tmp_path: Path,
) -> None:
    """The gate, restore (``_anchor_mismatch``) and seat-workspace
    checks call :func:`argv_template_match` without
    ``allow_binary_migration``; with an injected resolver proving both
    spellings the same file, only the explicit opt-in migrates."""

    binary = tmp_path / "bin" / "claude"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    template = _evidence_argv(str(binary), "--resume", SESSION)
    live = _evidence_argv("claude", "--resume", SESSION_2)

    def which(name: str) -> str | None:
        return str(binary) if name == "claude" else None

    common = {"session_id": SESSION_2, "wrapper_settings_retired": True, "which": which}
    assert argv_template_match(live, template, **common) is None
    assert (
        argv_template_match(live, template, allow_binary_migration=True, **common)
        == "binary_path_canonicalized"
    )
    assert migrated_template("binary_path_canonicalized", live, template) == tuple(
        live
    )
    assert migrated_template("exact", live, template) == tuple(template)
    # An unresolvable bare name is not the migration, even opted in.
    assert (
        argv_template_match(
            live,
            template,
            session_id=SESSION_2,
            wrapper_settings_retired=True,
            allow_binary_migration=True,
            which=lambda _name: None,
        )
        is None
    )


def _extra_flag(argv: list[str]) -> list[str]:
    return [*argv[:4], "--verbose", *argv[4:]]


def _moved_model(argv: list[str]) -> list[str]:
    # ``--model opus`` moved from after the permissions flag to the end.
    return [*argv[:4], *argv[6:], *argv[4:6]]


def _env_prefixed(argv: list[str]) -> list[str]:
    return ["env", "HARNESS_LANE_ROLE=review", *argv]


#: A session neither the anchor nor the rotation binds.
_OTHER_SESSION = "331c680b-2165-4ff8-90b4-6c9f41773e78"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "live",
    [
        pytest.param(
            _extra_flag(_evidence_argv("claude", "--resume", SESSION_2)),
            id="extra-flag",
        ),
        pytest.param(
            _moved_model(_evidence_argv("claude", "--resume", SESSION_2)),
            id="moved-flag",
        ),
        pytest.param(
            _evidence_argv("claude", "--session-id", _OTHER_SESSION),
            id="different-session-id",
        ),
        pytest.param(
            _evidence_argv("claude", "--resume", _OTHER_SESSION),
            id="resume-different-id",
        ),
        pytest.param(
            _env_prefixed(_evidence_argv("claude", "--resume", SESSION_2)),
            id="env-prefix",
        ),
        pytest.param(
            _evidence_argv("claude-beta", "--resume", SESSION_2), id="other-binary-name"
        ),
    ],
)
async def test_binary_migration_refuses_every_other_difference(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    claude_install: Path,
    live: list[str],
) -> None:
    seed_cell(database)
    entry = trust_package(tmp_path)
    predecessor = _capture_demo_anchor(
        database, entry, _evidence_argv(str(claude_install), "--session-id", SESSION)
    )

    verdict, port = await _rotate(database, bindings, entry, live)

    assert verdict is not None and verdict.confirmed is False
    assert port.confirmed == []
    assert control_operation_kinds(database) == [
        "channel.rebind_refused",
        "channel.approval_required",
    ]
    anchor = ChannelTrustAnchors(database, events=EventStore(database)).active_for_cell(
        "cell-demo"
    )
    assert anchor.anchor_id == predecessor.anchor_id


@pytest.mark.asyncio
async def test_binary_migration_refuses_a_bare_claude_resolving_to_another_binary(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    claude_install: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    impostor_dir = tmp_path / "impostor"
    impostor_dir.mkdir()
    impostor = impostor_dir / "claude"
    impostor.write_text("#!/bin/sh\n", encoding="utf-8")
    impostor.chmod(0o755)
    monkeypatch.setattr(process_identity, "MANAGED_SEARCH_PATH", str(impostor_dir))
    seed_cell(database)
    entry = trust_package(tmp_path)
    _capture_demo_anchor(
        database, entry, _evidence_argv(str(claude_install), "--session-id", SESSION)
    )

    verdict, port = await _rotate(
        database, bindings, entry, _evidence_argv("claude", "--resume", SESSION_2)
    )

    assert verdict is not None and verdict.confirmed is False
    assert port.confirmed == []
    assert "channel.rebind_refused" in control_operation_kinds(database)


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [True, False])
async def test_an_anchorless_cell_adopts_across_the_binary_spelling_only_when_managed(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    claude_install: Path,
    managed: bool,
) -> None:
    """Evidence (f), f4c3dcd6: a cell with no anchor row stays on the
    existing adopt path -- a proven sibling anchor is carried onto it
    before the gate runs. The binary migration applies there too, under
    the same managed-launch proof, storing the live argv; without it the
    existing ``channel.adopt_refused`` -> ``anchor_present`` path is
    unchanged."""

    seed_cell(database)
    seed_harness_cell(database)
    entry = trust_package(tmp_path)
    source = _capture_demo_anchor(
        database, entry, _evidence_argv(str(claude_install), "--session-id", SESSION)
    )
    binding = bind_harness_lead(bindings)
    _prove_managed(database, binding, managed=managed)
    live = _evidence_argv("claude", "--resume", HARNESS_SESSION)
    control = ControlOperations(database, events=EventStore(database))
    port = FakePort(screen=f"...\n{DIALOG_TEXT}\n")
    confirmer = trust_confirmer(database, port, entry, control=control, argv=live)

    verdict = await confirmer.confirm_seat(binding)

    anchors = ChannelTrustAnchors(database, events=EventStore(database))
    assert verdict is not None
    if managed:
        assert verdict.confirmed is True
        adopted = anchors.active_for_cell("cell-harness")
        assert adopted is not None
        assert adopted.launch_argv_template == tuple(live)
        row = database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'channel_trust_anchor.adopted'"
        ).fetchone()
        payload = json.loads(str(row["payload_json"]))
        assert payload["launch_template_match"] == "binary_path_canonicalized"
        assert payload["template_migrated"] is True
    else:
        assert verdict.confirmed is False
        assert verdict.first_failure == "anchor_present"
        assert control_operation_kinds(database) == [
            "channel.adopt_refused",
            "channel.approval_required",
        ]
        assert anchors.active_for_cell("cell-harness") is None
    assert anchors.active_for_cell("cell-demo").anchor_id == source.anchor_id
