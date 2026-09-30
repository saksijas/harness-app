"""The bounded dev-channel trust-anchor state machine (INFRA-197 v5.1).

Operator decision ``infra-197-trusted-channel-auto-approval-20260830-v1``:
after ONE exact manual trust event of ONE exact hermes-control
development-channel build, a narrowly scoped automatic confirmation may
stand in for Claude Code's per-launch development-channel dialog.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.channel_trust import (
    APPROVED_PROMPT_MARKERS,
    APPROVED_PROMPT_PATTERN,
    CHANNEL_ENTRY,
    ChannelTrustAnchors,
    ChannelTrustGate,
    TrustRefused,
    _argv_matches_template,
    _dialog_region,
    argv_template_match,
    displayed_channel_entries_valid,
    is_cmux_wrapper_settings,
    template_without_wrapper_settings,
)
from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

NOW = datetime(2026, 8, 30, 12, tzinfo=UTC)

CELL = "cell-trust-1"
PROFILE = "max-a"
WORKSPACE = "11111111-1111-4111-8111-111111111111"
SURFACE = "22222222-2222-4222-8222-222222222222"
SESSION = "33333333-3333-4333-8333-333333333333"
OTHER_UUID = "44444444-4444-4444-8444-444444444444"
# A second seat identity — the live coordinates a managed rotation
# leaves the successor bound to.
WORKSPACE_2 = "55555555-5555-4555-8555-555555555555"
SURFACE_2 = "66666666-6666-4666-8666-666666666666"
SESSION_2 = "77777777-7777-4777-8777-777777777777"
CONFIG_PATH_2 = f"/state/mcp/{SESSION_2}.mcp.json"
CONFIG_PATH = f"/state/mcp/{SESSION}.mcp.json"

# The approved fixed normalized prompt matcher: the code-owned
# four-marker dialog sequence, re.escape'd and joined by the exact
# bounded gap (Sol corrections b4b545f3 and f0a5a403). Transcribed
# independently here and pinned equal to the module's code-owned
# contract below.
PROMPT_GAP = r"[\s\S]{0,4000}?"
PROMPT_MARKERS = (
    "Loading development channels",
    CHANNEL_ENTRY,
    "I am using this for local development",
    "Enter to confirm",
)
PROMPT_PATTERN = PROMPT_GAP.join(re.escape(marker) for marker in PROMPT_MARKERS)


def test_the_approved_marker_sequence_is_the_code_owned_contract() -> None:
    """The module's code-owned approved sequence is exactly the real
    operator-approved four-marker hermes-control dialog (the shape the
    CLI's bounded prompt capture derives), CHANNEL_ENTRY included."""

    assert APPROVED_PROMPT_MARKERS == PROMPT_MARKERS
    assert CHANNEL_ENTRY in APPROVED_PROMPT_MARKERS
    assert APPROVED_PROMPT_PATTERN == PROMPT_PATTERN
DIALOG_TEXT = (
    "Loading development channels\n"
    f"  - {CHANNEL_ENTRY}\n"
    "  [x] I am using this for local development\n"
    "  Press Enter to confirm, Esc to cancel"
)


def _argv(session_id: str = SESSION, config_path: str = CONFIG_PATH) -> list[str]:
    return [
        "claude",
        "--session-id",
        session_id,
        "--dangerously-skip-permissions",
        "--mcp-config",
        config_path,
        "--dangerously-load-development-channels",
        CHANNEL_ENTRY,
    ]


def _resume_argv(
    session_id: str = SESSION, config_path: str = CONFIG_PATH
) -> list[str]:
    """The SAME launch composition as :func:`_argv`, named with the
    other Hermes-owned session selector: the shape a RESUMED seat
    launches (``claude --resume <uuid>``) rather than a genuinely new
    one (``claude --session-id <uuid>``)."""

    argv = _argv(session_id, config_path)
    assert argv[1] == "--session-id"
    argv[1] = "--resume"
    return argv


def _expected_dist_tree_sha256(root: Path) -> str:
    """Independent re-implementation of the packet's dist-tree digest
    contract, so the test does not simply echo the module under test."""

    digest = hashlib.sha256()
    relative_paths = sorted(
        str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()
    )
    for relative_path in relative_paths:
        file_sha256 = hashlib.sha256((root / relative_path).read_bytes()).hexdigest()
        digest.update(relative_path.encode())
        digest.update(file_sha256.encode())
    return digest.hexdigest()


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def events(database: Database) -> EventStore:
    return EventStore(database)


@pytest.fixture
def seeded_cell(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, 'demo', 'active', ?, ?, ?, ?)",
            (CELL, PROFILE, SESSION, NOW.isoformat(), NOW.isoformat()),
        )


@pytest.fixture
def control(database: Database, events: EventStore) -> ControlOperations:
    return ControlOperations(database, events=events, now=lambda: NOW)


@pytest.fixture
def anchors(database: Database, events: EventStore) -> ChannelTrustAnchors:
    return ChannelTrustAnchors(database, events=events, now=lambda: NOW)


def _write_package(package_root: Path) -> tuple[Path, Path]:
    """Lay out one channel package (manifest, entry, and one extra
    dist file) under ``package_root``; every call with byte-identical
    file contents produces byte-identical entry/dist-tree digests
    regardless of the path — the content that ``rebind`` requires
    equal is never the path."""

    dist = package_root / "dist"
    (dist / "lib").mkdir(parents=True)
    (package_root / "package.json").write_text(
        json.dumps({"name": "hermes-control-channel", "version": "1.2.3"}),
        encoding="utf-8",
    )
    entry_path = dist / "index.js"
    entry_path.write_text("console.log('hermes-control');\n", encoding="utf-8")
    (dist / "lib" / "util.js").write_text("module.exports = {};\n", encoding="utf-8")
    return package_root, entry_path


@pytest.fixture
def package(tmp_path: Path) -> tuple[Path, Path]:
    return _write_package(tmp_path / "channel-pkg")


def _capture(
    anchors: ChannelTrustAnchors,
    *,
    package_root: Path,
    entry_path: Path,
    prompt_pattern: str | None = PROMPT_PATTERN,
    cell_id: str = CELL,
    launch_argv_template: list[str] | None = None,
):
    return anchors.capture(
        cell_id=cell_id,
        profile_alias=PROFILE,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=(
            _argv() if launch_argv_template is None else launch_argv_template
        ),
        workspace_uuid=WORKSPACE,
        surface_uuid=SURFACE,
        session_id=SESSION,
        prompt_pattern=prompt_pattern,
    )


class _Confirm:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1


class _ReadScreen:
    """Fails the test if invoked when no text was ever expected to be
    read — most tests pass ``screen_text`` directly to ``evaluate``."""

    def __init__(self, text: str | None = None) -> None:
        self.calls = 0
        self.text = text

    def __call__(self) -> str:
        self.calls += 1
        if self.text is None:
            raise AssertionError("read_screen should not have been called")
        return self.text


def _make_gate(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    *,
    screen_text: str | None = None,
) -> tuple[ChannelTrustGate, _Confirm, _ReadScreen]:
    confirm = _Confirm()
    read_screen = _ReadScreen(screen_text)
    gate = ChannelTrustGate(database, events, anchors, control, read_screen, confirm)
    return gate, confirm, read_screen


def _evaluate(
    gate: ChannelTrustGate,
    *,
    entry_path: Path,
    package_root: Path,
    session_id: str = SESSION,
    workspace_uuid: str = WORKSPACE,
    surface_uuid: str = SURFACE,
    profile_alias: str = PROFILE,
    cell_id: str = CELL,
    argv: list[str] | None = None,
    screen_text: str | None = None,
):
    return gate.evaluate(
        cell_id=cell_id,
        session_id=session_id,
        workspace_uuid=workspace_uuid,
        surface_uuid=surface_uuid,
        profile_alias=profile_alias,
        entry_path=entry_path,
        package_root=package_root,
        launch_argv=_argv() if argv is None else argv,
        screen_text=screen_text,
    )


# --------------------------------------------------------------------
# ChannelTrustAnchors.capture
# --------------------------------------------------------------------


def test_capture_records_every_measured_fact(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path]
) -> None:
    package_root, entry_path = package

    anchor = _capture(anchors, package_root=package_root, entry_path=entry_path)

    assert anchor.state == "active"
    assert anchor.cell_id == CELL
    assert anchor.profile_alias == PROFILE
    assert anchor.canonical_entry_path == str(entry_path)
    assert anchor.entry_owner_uid == entry_path.stat().st_uid
    assert anchor.entry_sha256 == hashlib.sha256(entry_path.read_bytes()).hexdigest()
    assert anchor.dist_tree_sha256 == _expected_dist_tree_sha256(package_root)
    assert anchor.manifest_name == "hermes-control-channel"
    assert anchor.manifest_version == "1.2.3"
    assert anchor.channel_entry == CHANNEL_ENTRY
    assert anchor.launch_argv_template == tuple(_argv())
    assert anchor.workspace_uuid == WORKSPACE
    assert anchor.surface_uuid == SURFACE
    assert anchor.session_id == SESSION
    assert anchor.prompt_pattern == PROMPT_PATTERN
    assert anchor.build_mtime == datetime.fromtimestamp(
        entry_path.stat().st_mtime, tz=UTC
    ).isoformat()
    assert anchors.active_for_cell(CELL) == anchor
    assert anchors.get(anchor.anchor_id) == anchor


def test_capture_prompt_pattern_may_be_none_pending(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path]
) -> None:
    package_root, entry_path = package

    anchor = _capture(
        anchors, package_root=package_root, entry_path=entry_path, prompt_pattern=None
    )

    assert anchor.prompt_pattern is None
    assert anchor.state == "active"


def test_capture_refuses_a_second_active_anchor_for_the_same_cell(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path]
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)

    with pytest.raises(TrustRefused, match="already has an active"):
        _capture(anchors, package_root=package_root, entry_path=entry_path)


def test_capture_retire_then_recapture_succeeds(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path]
) -> None:
    package_root, entry_path = package
    first = _capture(anchors, package_root=package_root, entry_path=entry_path)

    anchors.retire(first.anchor_id)
    second = _capture(anchors, package_root=package_root, entry_path=entry_path)

    assert second.anchor_id != first.anchor_id
    assert anchors.get(first.anchor_id).state == "retired"
    assert anchors.active_for_cell(CELL) == second


def test_capture_refuses_when_entry_path_is_a_symlink(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path], tmp_path: Path
) -> None:
    package_root, entry_path = package
    real_target = tmp_path / "elsewhere.js"
    real_target.write_text("evil\n", encoding="utf-8")
    entry_path.unlink()
    entry_path.symlink_to(real_target)

    with pytest.raises(TrustRefused, match="symlink"):
        _capture(anchors, package_root=package_root, entry_path=entry_path)


def test_capture_refuses_wrong_channel_entry(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path]
) -> None:
    package_root, entry_path = package

    with pytest.raises(TrustRefused, match="channel_entry"):
        anchors.capture(
            cell_id=CELL,
            profile_alias=PROFILE,
            entry_path=entry_path,
            package_root=package_root,
            channel_entry="plugin:fakechat@claude-plugins-official",
            launch_argv_template=_argv(),
            workspace_uuid=WORKSPACE,
            surface_uuid=SURFACE,
            session_id=SESSION,
            prompt_pattern=PROMPT_PATTERN,
        )


# --------------------------------------------------------------------
# ChannelTrustAnchors.complete_prompt
# --------------------------------------------------------------------


def test_complete_prompt_binds_then_gate_full_matches(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    anchor = _capture(
        anchors, package_root=package_root, entry_path=entry_path, prompt_pattern=None
    )

    completed = anchors.complete_prompt(anchor.anchor_id, PROMPT_PATTERN)
    assert completed.prompt_pattern == PROMPT_PATTERN

    screen_text = f"...\n{DIALOG_TEXT}\n"
    gate, confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=screen_text
    )
    result = _evaluate(
        gate, entry_path=entry_path, package_root=package_root, screen_text=screen_text
    )

    assert result.confirmed is True
    assert confirm.calls == 1


def test_complete_prompt_refuses_a_second_bind(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path]
) -> None:
    package_root, entry_path = package
    anchor = _capture(
        anchors, package_root=package_root, entry_path=entry_path, prompt_pattern=None
    )
    anchors.complete_prompt(anchor.anchor_id, PROMPT_PATTERN)

    with pytest.raises(TrustRefused, match="already has a bound"):
        anchors.complete_prompt(anchor.anchor_id, PROMPT_PATTERN)


def test_complete_prompt_refuses_a_non_fixed_matcher(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path]
) -> None:
    package_root, entry_path = package
    anchor = _capture(
        anchors, package_root=package_root, entry_path=entry_path, prompt_pattern=None
    )

    with pytest.raises(TrustRefused, match="fixed normalized"):
        anchors.complete_prompt(anchor.anchor_id, "(unterminated[")


# --------------------------------------------------------------------
# ChannelTrustAnchors.rebind
# --------------------------------------------------------------------


def test_rebind_retires_predecessor_and_captures_successor_atomically(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    package_root, entry_path = package
    predecessor = _capture(anchors, package_root=package_root, entry_path=entry_path)

    # A rotation that also bumped the runtime generation: a new
    # canonical path, byte-identical content.
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")

    successor = anchors.rebind(
        cell_id=CELL,
        profile_alias=PROFILE,
        entry_path=rotated_entry,
        package_root=rotated_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=_argv(SESSION_2, CONFIG_PATH_2),
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        session_id=SESSION_2,
    )

    assert successor.anchor_id != predecessor.anchor_id
    # The predecessor's prompt evidence is carried forward exactly —
    # rebind never re-proves the prompt shape.
    assert successor.prompt_pattern == predecessor.prompt_pattern
    # Identity/location facts are all rebound to the live seat.
    assert successor.canonical_entry_path == str(rotated_entry)
    assert successor.build_mtime == datetime.fromtimestamp(
        rotated_entry.stat().st_mtime, tz=UTC
    ).isoformat()
    assert successor.session_id == SESSION_2
    assert successor.workspace_uuid == WORKSPACE_2
    assert successor.surface_uuid == SURFACE_2
    # The trusted launch template is carried forward verbatim (Sol
    # correction f7f6471c): the replacement's argv only had to MATCH
    # it under the bounded session substitutions — it never becomes
    # the baseline.
    assert successor.launch_argv_template == predecessor.launch_argv_template
    assert successor.launch_argv_template == tuple(_argv())
    assert successor.profile_alias == predecessor.profile_alias
    # Content facts are unchanged — that equality is what authorized
    # the carry-forward.
    assert successor.entry_sha256 == predecessor.entry_sha256
    assert successor.dist_tree_sha256 == predecessor.dist_tree_sha256
    assert successor.manifest_name == predecessor.manifest_name
    assert successor.manifest_version == predecessor.manifest_version
    assert successor.entry_owner_uid == predecessor.entry_owner_uid
    assert successor.state == "active"

    assert anchors.get(predecessor.anchor_id).state == "retired"
    assert anchors.active_for_cell(CELL) == successor

    rows = database.execute(
        "SELECT event_type, aggregate_id, payload_json FROM events "
        "WHERE aggregate_type = 'channel_trust_anchor' ORDER BY sequence"
    ).fetchall()
    assert [str(row["event_type"]) for row in rows] == [
        "channel_trust_anchor.captured",
        "channel_trust_anchor.retired",
        "channel_trust_anchor.rebound",
    ]
    assert str(rows[1]["aggregate_id"]) == predecessor.anchor_id
    rebound_payload = json.loads(str(rows[2]["payload_json"]))
    assert rebound_payload["predecessor_anchor_id"] == predecessor.anchor_id
    assert rebound_payload["cell_id"] == CELL
    assert rebound_payload["profile_alias"] == PROFILE
    assert rebound_payload["canonical_entry_path"] == str(rotated_entry)
    assert rebound_payload["session_id"] == SESSION_2


def test_rebind_refuses_on_content_digest_mismatch_with_zero_mutation(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    package_root, entry_path = package
    predecessor = _capture(anchors, package_root=package_root, entry_path=entry_path)

    drifted_root, drifted_entry = _write_package(tmp_path / "channel-pkg-drifted")
    # A genuinely different build at the new location — not the same
    # content the operator trusted.
    drifted_entry.write_text("console.log('different!');\n", encoding="utf-8")

    before = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()

    with pytest.raises(TrustRefused, match="new trust decision"):
        anchors.rebind(
            cell_id=CELL,
            profile_alias=PROFILE,
            entry_path=drifted_entry,
            package_root=drifted_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=_argv(SESSION_2, CONFIG_PATH_2),
            workspace_uuid=WORKSPACE_2,
            surface_uuid=SURFACE_2,
            session_id=SESSION_2,
        )

    after = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()
    assert [(str(row["anchor_id"]), str(row["state"])) for row in before] == [
        (str(row["anchor_id"]), str(row["state"])) for row in after
    ]
    assert anchors.get(predecessor.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == predecessor


def test_rebind_refuses_on_a_symlinked_entry_path_with_zero_mutation(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """INFRA-281: a non-canonical replacement entry path -- a real
    symlink swapped in, not a legitimate generation bump -- refuses
    exactly like :func:`_require_no_symlinks` already guards
    :meth:`capture` (``test_capture_refuses_when_entry_path_is_a_
    symlink``); ``rebind`` re-measures at the NEW path and must apply
    the same guard before ever comparing content, with zero database
    mutation and the predecessor left active."""

    package_root, entry_path = package
    predecessor = _capture(anchors, package_root=package_root, entry_path=entry_path)

    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    real_target = tmp_path / "elsewhere.js"
    real_target.write_text("evil\n", encoding="utf-8")
    rotated_entry.unlink()
    rotated_entry.symlink_to(real_target)

    before = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()

    with pytest.raises(TrustRefused, match="symlink"):
        anchors.rebind(
            cell_id=CELL,
            profile_alias=PROFILE,
            entry_path=rotated_entry,
            package_root=rotated_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=_argv(SESSION_2, CONFIG_PATH_2),
            workspace_uuid=WORKSPACE_2,
            surface_uuid=SURFACE_2,
            session_id=SESSION_2,
        )

    after = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()
    assert [(str(row["anchor_id"]), str(row["state"])) for row in before] == [
        (str(row["anchor_id"]), str(row["state"])) for row in after
    ]
    assert anchors.get(predecessor.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == predecessor


def test_rebind_refuses_with_no_active_anchor(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path]
) -> None:
    package_root, entry_path = package

    with pytest.raises(TrustRefused, match="no active channel trust anchor"):
        anchors.rebind(
            cell_id=CELL,
            profile_alias=PROFILE,
            entry_path=entry_path,
            package_root=package_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=_argv(SESSION_2, CONFIG_PATH_2),
            workspace_uuid=WORKSPACE_2,
            surface_uuid=SURFACE_2,
            session_id=SESSION_2,
        )


def test_rebind_refuses_a_predecessor_with_prompt_evidence_pending(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path]
) -> None:
    package_root, entry_path = package
    _capture(
        anchors, package_root=package_root, entry_path=entry_path, prompt_pattern=None
    )

    with pytest.raises(TrustRefused, match="not yet fully proven"):
        anchors.rebind(
            cell_id=CELL,
            profile_alias=PROFILE,
            entry_path=entry_path,
            package_root=package_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=_argv(SESSION_2, CONFIG_PATH_2),
            workspace_uuid=WORKSPACE_2,
            surface_uuid=SURFACE_2,
            session_id=SESSION_2,
        )


def test_rebind_is_idempotent_for_an_already_matching_active_anchor(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    package_root, entry_path = package
    anchor = _capture(anchors, package_root=package_root, entry_path=entry_path)

    returned = anchors.rebind(
        cell_id=CELL,
        profile_alias=PROFILE,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=_argv(),
        workspace_uuid=WORKSPACE,
        surface_uuid=SURFACE,
        session_id=SESSION,
    )

    assert returned == anchor
    assert anchors.get(anchor.anchor_id).state == "active"
    rows = database.execute(
        "SELECT event_type FROM events "
        "WHERE aggregate_type = 'channel_trust_anchor' ORDER BY sequence"
    ).fetchall()
    # No extra events — an already-matching call is not a new trust
    # decision.
    assert [str(row["event_type"]) for row in rows] == [
        "channel_trust_anchor.captured"
    ]


# --------------------------------------------------------------------
# ChannelTrustAnchors.rebind — profile / launch-template continuity
# (Sol correction f7f6471c)
# --------------------------------------------------------------------

# A third seat identity for chained-rotation and drift cases.
SESSION_3 = "88888888-8888-4888-8888-888888888888"
CONFIG_PATH_3 = f"/state/mcp/{SESSION_3}.mcp.json"

# The different healthy profile a managed account rotation selects
# (Sol correction 531484d2) — never equal to the anchor's own.
SELECTED_PROFILE = "max-b"
assert SELECTED_PROFILE != PROFILE


def _seat_replacement(
    database: Database,
    *,
    session_id: str = SESSION_2,
    profile_alias: str = SELECTED_PROFILE,
    workspace_uuid: str = WORKSPACE_2,
    surface_uuid: str = SURFACE_2,
    via_intent: bool = True,
    activate: bool = True,
    cell_id: str = CELL,
):
    """Seat a replacement lead the way Hermes does: a write-ahead
    activation intent naming the selected session/profile, bound to
    the returned workspace as a residual row, then promoted to the
    cell's single active binding. ``via_intent=False`` mints a bare
    binding outside the intent path; ``activate=False`` leaves the
    bound row residual."""

    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    ref = CmuxSurfaceRef(workspace_uuid=workspace_uuid, surface_uuid=surface_uuid)
    if not via_intent:
        return bindings.bind_lead(
            project_key="demo",
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            ref=ref,
        )
    intent = bindings.record_intent(
        project_key="demo",
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
    )
    bound = bindings.bind_intent(intent.intent_id, ref=ref)
    if not activate:
        return bound
    return bindings.activate_residual(bound.binding_id)


def _anchor_rows(database: Database) -> list[tuple[str, str, str, str]]:
    rows = database.execute(
        "SELECT anchor_id, state, profile_alias, launch_argv_template_json "
        "FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()
    return [
        (
            str(row["anchor_id"]),
            str(row["state"]),
            str(row["profile_alias"]),
            str(row["launch_argv_template_json"]),
        )
        for row in rows
    ]


def _anchor_event_types(database: Database) -> list[str]:
    rows = database.execute(
        "SELECT event_type FROM events "
        "WHERE aggregate_type = 'channel_trust_anchor' ORDER BY sequence"
    ).fetchall()
    return [str(row["event_type"]) for row in rows]


def _rebind_rotated(
    anchors: ChannelTrustAnchors,
    *,
    package_root: Path,
    entry_path: Path,
    profile_alias: str = PROFILE,
    launch_argv_template: list[str] | None = None,
    session_id: str = SESSION_2,
):
    return anchors.rebind(
        cell_id=CELL,
        profile_alias=profile_alias,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=(
            _argv(SESSION_2, CONFIG_PATH_2)
            if launch_argv_template is None
            else launch_argv_template
        ),
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        session_id=session_id,
    )


def test_rebind_refuses_a_profile_mismatch_with_zero_mutation(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """Byte-identical content at the new path, a well-formed rotated
    argv — but a different profile alias that no durable Hermes
    replacement selection names. The operator trusted ONE profile; a
    caller argument alone may not re-home trust to another."""

    package_root, entry_path = package
    predecessor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="Harness-selected replacement binding"):
        _rebind_rotated(
            anchors,
            package_root=rotated_root,
            entry_path=rotated_entry,
            profile_alias="max-z",
        )

    assert _anchor_rows(database) == before
    assert anchors.get(predecessor.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == predecessor
    assert _anchor_event_types(database) == ["channel_trust_anchor.captured"]


def _drift_argv(mutate) -> list[str]:
    argv = _argv(SESSION_2, CONFIG_PATH_2)
    return mutate(argv)


@pytest.mark.parametrize(
    "drifted_argv",
    [
        pytest.param(
            _drift_argv(lambda a: [*a, "--verbose"]),
            id="extra-flag-appended",
        ),
        pytest.param(
            _drift_argv(lambda a: [*a[:3], "--add-dir", "/", *a[3:]]),
            id="extra-flag-inserted",
        ),
        pytest.param(
            _drift_argv(
                lambda a: [t for t in a if t != "--dangerously-skip-permissions"]
            ),
            id="fixed-flag-dropped",
        ),
        pytest.param(
            _drift_argv(lambda a: [*a[:3], "--permission-mode=bypass", *a[4:]]),
            id="fixed-flag-substituted",
        ),
        pytest.param(
            _drift_argv(lambda a: ["/usr/local/bin/claude", *a[1:]]),
            id="executable-token-changed",
        ),
        pytest.param(
            _argv(SESSION_3, CONFIG_PATH_2),
            id="session-uuid-slot-is-another-session",
        ),
        pytest.param(
            _argv(SESSION_2, CONFIG_PATH_3),
            id="config-path-is-another-sessions",
        ),
        pytest.param(
            _argv(SESSION_2, f"/state/mcp/{SESSION_2}.json"),
            id="config-path-not-mcp-json",
        ),
        pytest.param(
            _argv(SESSION_2, f"/state/mcp/$(x)/{SESSION_2}.mcp.json"),
            id="config-path-with-metacharacter",
        ),
        pytest.param(
            _argv(SESSION_2, f"state/mcp/{SESSION_2}.mcp.json"),
            id="config-path-relative",
        ),
        pytest.param(
            _drift_argv(
                lambda a: [*a, "--dangerously-load-development-channels", CHANNEL_ENTRY]
            ),
            id="second-channel-entry",
        ),
        pytest.param([], id="empty-argv"),
    ],
)
def test_rebind_refuses_arbitrary_launch_argument_drift_with_zero_mutation(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
    drifted_argv: list[str],
) -> None:
    """Same profile, byte-identical content — but the replacement's
    argv differs from the trusted template somewhere OTHER than the two
    bounded session slots. Refused before anything is measured or
    retired: the predecessor stays active and no row or event moves."""

    package_root, entry_path = package
    predecessor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="trusted launch template"):
        _rebind_rotated(
            anchors,
            package_root=rotated_root,
            entry_path=rotated_entry,
            launch_argv_template=drifted_argv,
        )

    assert _anchor_rows(database) == before
    assert anchors.get(predecessor.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == predecessor
    assert _anchor_event_types(database) == ["channel_trust_anchor.captured"]


def test_rebind_refuses_drift_before_the_idempotent_no_op(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """Even a call that names the anchor's OWN seat exactly is refused
    when it arrives with a different profile or launch composition —
    drift is never a no-op, it is a refusal with zero mutation."""

    package_root, entry_path = package
    anchor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="Harness-selected replacement binding"):
        anchors.rebind(
            cell_id=CELL,
            profile_alias="max-z",
            entry_path=entry_path,
            package_root=package_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=_argv(),
            workspace_uuid=WORKSPACE,
            surface_uuid=SURFACE,
            session_id=SESSION,
        )
    with pytest.raises(TrustRefused, match="trusted launch template"):
        anchors.rebind(
            cell_id=CELL,
            profile_alias=PROFILE,
            entry_path=entry_path,
            package_root=package_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=[*_argv(), "--verbose"],
            workspace_uuid=WORKSPACE,
            surface_uuid=SURFACE,
            session_id=SESSION,
        )

    assert _anchor_rows(database) == before
    assert anchors.active_for_cell(CELL) == anchor
    assert _anchor_event_types(database) == ["channel_trust_anchor.captured"]


def test_rebind_carries_trust_to_the_hermes_selected_replacement_profile(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
    tmp_path: Path,
) -> None:
    """Sol correction 531484d2: a realistic managed account rotation —
    the anchor was trusted on profile A, Hermes selected a different
    healthy profile B for the replacement and durably seated it (write-
    ahead intent → bound residual → active lead binding), and the
    replacement's argv matches the trusted template under the bounded
    session substitutions. The rebind honors B because the durable seat
    proves it was Hermes's selection, carries content + prompt +
    template forward unchanged, and the gate then auto-confirms the
    rotated seat under B with exactly one Enter."""

    package_root, entry_path = package
    predecessor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    seat = _seat_replacement(database)

    successor = _rebind_rotated(
        anchors,
        package_root=rotated_root,
        entry_path=rotated_entry,
        profile_alias=SELECTED_PROFILE,
    )

    assert successor.profile_alias == SELECTED_PROFILE
    assert successor.session_id == SESSION_2
    assert successor.surface_uuid == SURFACE_2
    assert successor.workspace_uuid == WORKSPACE_2
    assert successor.launch_argv_template == predecessor.launch_argv_template
    assert successor.prompt_pattern == predecessor.prompt_pattern
    assert successor.entry_sha256 == predecessor.entry_sha256
    assert anchors.get(predecessor.anchor_id).state == "retired"
    assert anchors.active_for_cell(CELL) == successor

    rows = database.execute(
        "SELECT event_type, payload_json FROM events "
        "WHERE aggregate_type = 'channel_trust_anchor' ORDER BY sequence"
    ).fetchall()
    assert [str(row["event_type"]) for row in rows] == [
        "channel_trust_anchor.captured",
        "channel_trust_anchor.retired",
        "channel_trust_anchor.rebound",
    ]
    payload = json.loads(str(rows[2]["payload_json"]))
    assert payload["profile_alias"] == SELECTED_PROFILE
    assert payload["predecessor_profile_alias"] == PROFILE
    assert payload["selected_binding_id"] == seat.binding_id
    intent_row = database.execute(
        "SELECT intent_id FROM cmux_activation_intents WHERE binding_id = ?",
        (seat.binding_id,),
    ).fetchone()
    assert payload["selected_intent_id"] == str(intent_row["intent_id"])

    screen_text = f"...\n{DIALOG_TEXT}\n"
    gate, confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=screen_text
    )
    result = _evaluate(
        gate,
        entry_path=rotated_entry,
        package_root=rotated_root,
        session_id=SESSION_2,
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        profile_alias=SELECTED_PROFILE,
        argv=_argv(SESSION_2, CONFIG_PATH_2),
        screen_text=screen_text,
    )
    assert result.confirmed is True
    assert result.anchor_id == successor.anchor_id
    assert confirm.calls == 1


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


def _stage_takeover_permit(
    database: Database,
    *,
    cell_id: str = CELL,
    project_key: str = "demo",
    incumbent_session_id: str = SESSION,
    replacement_session_id: str = SESSION_2,
    replacement_profile_alias: str = SELECTED_PROFILE,
    now: datetime | None = None,
    ttl_minutes: int = 45,
):
    """Durably stage a real acknowledged handoff plus a live, unexpired
    execution permit naming ``replacement_session_id``/
    ``replacement_profile_alias`` as ``cell_id``'s replacement
    (INFRA-302) -- the exact durable shape ``lead_seat_row`` requires.
    ``now`` defaults to the real wall clock (never the fixed ``NOW``
    fixture): ``lead_seat_row`` -- called by ``_selected_replacement``
    with no ``now=`` override -- compares the permit's ``expires_at``
    against the real current time."""

    from datetime import timedelta
    from uuid import UUID

    from hermes_orchestrator.handoff_permits import HandoffExecutionPermits
    from hermes_orchestrator.handoffs import HandoffService

    now = now if now is not None else datetime.now(UTC)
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


def test_rebind_carries_trust_to_the_exact_staged_replacement_seat(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
    tmp_path: Path,
) -> None:
    """INFRA-302: a visible takeover stages the replacement's workspace
    BESIDE the still-active incumbent -- the seat never activates until
    the transfer commits. ``_selected_replacement`` (``lead_seat_row``)
    still proves Hermes's selection from the residual row alone, once a
    real, acknowledged handoff and a live execution permit name exactly
    this session/profile -- so the rebind still honors it."""

    package_root, entry_path = package
    predecessor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    seat = _seat_replacement(database, activate=False)
    _stage_takeover_permit(database)

    successor = _rebind_rotated(
        anchors,
        package_root=rotated_root,
        entry_path=rotated_entry,
        profile_alias=SELECTED_PROFILE,
    )

    assert successor.profile_alias == SELECTED_PROFILE
    assert successor.session_id == SESSION_2
    assert anchors.get(predecessor.anchor_id).state == "retired"
    assert anchors.active_for_cell(CELL) == successor
    rows = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'channel_trust_anchor.rebound'"
    ).fetchall()
    payload = json.loads(str(rows[0]["payload_json"]))
    assert payload["selected_binding_id"] == seat.binding_id
    assert bindings_state(database, seat.binding_id) == "residual"


def bindings_state(database: Database, binding_id: str) -> str:
    row = database.execute(
        "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
        (binding_id,),
    ).fetchone()
    assert row is not None
    return str(row["state"])


def test_rebind_refuses_the_staged_replacement_once_its_permit_is_revoked(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    seeded_cell: None,
    tmp_path: Path,
) -> None:
    package_root, entry_path = package
    predecessor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    _seat_replacement(database, activate=False)
    _acknowledged, permit, permits = _stage_takeover_permit(database)
    permits.revoke(permit.permit_id, reason="test: superseded")
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="Harness-selected replacement binding"):
        _rebind_rotated(
            anchors,
            package_root=rotated_root,
            entry_path=rotated_entry,
            profile_alias=SELECTED_PROFILE,
        )

    assert _anchor_rows(database) == before
    assert anchors.get(predecessor.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == predecessor


def test_rebind_to_the_same_profile_needs_no_seat_binding(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """A same-profile restart or rotation carries the operator-trusted
    profile itself — no durable selection proof is consulted, exactly
    as before correction 531484d2 (no seat rows exist here at all)."""

    package_root, entry_path = package
    predecessor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")

    successor = _rebind_rotated(
        anchors, package_root=rotated_root, entry_path=rotated_entry
    )

    assert successor.profile_alias == PROFILE == predecessor.profile_alias
    assert anchors.get(predecessor.anchor_id).state == "retired"
    rows = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'channel_trust_anchor.rebound'"
    ).fetchall()
    payload = json.loads(str(rows[0]["payload_json"]))
    assert payload["selected_binding_id"] is None
    assert payload["selected_intent_id"] is None


def _tamper_intent_profile(database: Database, binding_id: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE cmux_activation_intents SET profile_alias = 'max-q' "
            "WHERE binding_id = ?",
            (binding_id,),
        )


@pytest.mark.parametrize(
    "seat",
    [
        pytest.param(
            lambda database: None,
            id="no-seat-binding-at-all",
        ),
        pytest.param(
            lambda database: _seat_replacement(database, via_intent=False),
            id="binding-minted-outside-the-intent-path",
        ),
        pytest.param(
            lambda database: _seat_replacement(database, activate=False),
            id="binding-still-residual",
        ),
        pytest.param(
            lambda database: _seat_replacement(database, profile_alias="max-q"),
            id="seat-selected-another-profile",
        ),
        pytest.param(
            lambda database: _seat_replacement(database, session_id=SESSION_3),
            id="seat-selected-another-session",
        ),
        pytest.param(
            lambda database: _seat_replacement(database, surface_uuid=SURFACE),
            id="seat-on-another-surface",
        ),
        pytest.param(
            lambda database: _seat_replacement(database, workspace_uuid=WORKSPACE),
            id="seat-in-another-workspace",
        ),
        pytest.param(
            lambda database: _tamper_intent_profile(
                database, _seat_replacement(database).binding_id
            ),
            id="intent-disagrees-with-its-binding",
        ),
    ],
)
def test_rebind_refuses_a_profile_the_durable_seat_did_not_select(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
    seat,
) -> None:
    """The caller asks to carry trust to profile B, but Hermes's durable
    seat evidence does not prove B was selected for exactly this
    session/surface: refused before anything is measured or retired,
    with the predecessor still active and no row or event moved."""

    package_root, entry_path = package
    predecessor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    seat(database)
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="Harness-selected replacement binding"):
        _rebind_rotated(
            anchors,
            package_root=rotated_root,
            entry_path=rotated_entry,
            profile_alias=SELECTED_PROFILE,
        )

    assert _anchor_rows(database) == before
    assert anchors.get(predecessor.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == predecessor
    assert _anchor_event_types(database) == ["channel_trust_anchor.captured"]


def test_rebind_succeeds_only_under_the_bounded_session_substitutions(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
    tmp_path: Path,
) -> None:
    """The one shape that carries forward: the replacement argv equals
    the trusted template except for the session-UUID slot and the
    session-scoped MCP config path (here even in a different, still
    well-formed directory). The successor persists the PREDECESSOR's
    template verbatim — so the config directory the replacement chose
    does not become the baseline — and a further rotation from that
    successor matches against the same original template. The gate
    then auto-confirms each rotated seat's live argv."""

    package_root, entry_path = package
    predecessor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    relocated_config = f"/var/run/hermes/{SESSION_2}.mcp.json"

    successor = _rebind_rotated(
        anchors,
        package_root=rotated_root,
        entry_path=rotated_entry,
        launch_argv_template=_argv(SESSION_2, relocated_config),
    )

    assert successor.session_id == SESSION_2
    assert successor.profile_alias == PROFILE
    assert successor.launch_argv_template == predecessor.launch_argv_template
    assert relocated_config not in successor.launch_argv_template
    assert anchors.get(predecessor.anchor_id).state == "retired"

    screen_text = f"...\n{DIALOG_TEXT}\n"
    gate, confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=screen_text
    )
    result = _evaluate(
        gate,
        entry_path=rotated_entry,
        package_root=rotated_root,
        session_id=SESSION_2,
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        argv=_argv(SESSION_2, relocated_config),
        screen_text=screen_text,
    )
    assert result.confirmed is True
    assert result.anchor_id == successor.anchor_id
    assert confirm.calls == 1

    # A second managed rotation from the successor: still measured
    # against the ORIGINAL trusted template, so the same bounded
    # substitutions for the third session are the only thing accepted.
    third = anchors.rebind(
        cell_id=CELL,
        profile_alias=PROFILE,
        entry_path=rotated_entry,
        package_root=rotated_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=_argv(SESSION_3, CONFIG_PATH_3),
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE,
        session_id=SESSION_3,
    )
    assert third.launch_argv_template == predecessor.launch_argv_template
    assert third.session_id == SESSION_3
    assert anchors.get(successor.anchor_id).state == "retired"

    with pytest.raises(TrustRefused, match="trusted launch template"):
        anchors.rebind(
            cell_id=CELL,
            profile_alias=PROFILE,
            entry_path=rotated_entry,
            package_root=rotated_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=[*_argv(SESSION_2, CONFIG_PATH_2), "--verbose"],
            workspace_uuid=WORKSPACE_2,
            surface_uuid=SURFACE_2,
            session_id=SESSION_2,
        )
    assert anchors.active_for_cell(CELL) == third


# --------------------------------------------------------------------
# ChannelTrustAnchors.recover (INFRA-261 requirement 3): atomically
# replace a cell's active anchor when it names a session that is no
# longer live -- the supported recovery path for a stale anchor left
# behind by a failed/re-adopted seat, with no raw database edit.
# --------------------------------------------------------------------


def _recover(
    anchors: ChannelTrustAnchors,
    *,
    package_root: Path,
    entry_path: Path,
    stale_session_is_live: bool = False,
    cell_id: str = CELL,
    session_id: str = SESSION_2,
    prompt_pattern: str | None = PROMPT_PATTERN,
    launch_argv_template: list[str] | None = None,
):
    return anchors.recover(
        cell_id=cell_id,
        profile_alias=PROFILE,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=(
            _argv(session_id, CONFIG_PATH_2)
            if launch_argv_template is None
            else launch_argv_template
        ),
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        session_id=session_id,
        stale_session_is_live=stale_session_is_live,
        prompt_pattern=prompt_pattern,
    )


def test_recover_replaces_a_stale_active_anchor_for_a_retired_session_from_the_live_prompt(  # noqa: E501
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    package_root, entry_path = package
    stale = _capture(anchors, package_root=package_root, entry_path=entry_path)

    successor = _recover(anchors, package_root=package_root, entry_path=entry_path)

    assert successor.anchor_id != stale.anchor_id
    assert successor.state == "active"
    assert successor.session_id == SESSION_2
    assert successor.workspace_uuid == WORKSPACE_2
    assert successor.surface_uuid == SURFACE_2
    assert successor.profile_alias == PROFILE
    assert successor.entry_sha256 == stale.entry_sha256
    assert successor.dist_tree_sha256 == stale.dist_tree_sha256
    assert successor.manifest_name == stale.manifest_name
    assert successor.manifest_version == stale.manifest_version
    assert successor.entry_owner_uid == stale.entry_owner_uid

    assert anchors.get(stale.anchor_id).state == "retired"
    assert anchors.active_for_cell(CELL) == successor
    # Exactly one active anchor for the cell.
    rows = database.execute(
        "SELECT anchor_id FROM channel_trust_anchors "
        "WHERE cell_id = ? AND state = 'active'",
        (CELL,),
    ).fetchall()
    assert [str(row["anchor_id"]) for row in rows] == [successor.anchor_id]

    rows = database.execute(
        "SELECT event_type, aggregate_id, payload_json FROM events "
        "WHERE aggregate_type = 'channel_trust_anchor' ORDER BY sequence"
    ).fetchall()
    assert [str(row["event_type"]) for row in rows] == [
        "channel_trust_anchor.captured",
        "channel_trust_anchor.retired",
        "channel_trust_anchor.captured",
    ]
    assert str(rows[1]["aggregate_id"]) == stale.anchor_id
    retired_payload = json.loads(str(rows[1]["payload_json"]))
    assert retired_payload["reason"] == "recovered"
    assert str(rows[2]["aggregate_id"]) == successor.anchor_id
    captured_payload = json.loads(str(rows[2]["payload_json"]))
    assert captured_payload["recovered_from"] == stale.anchor_id
    assert captured_payload["session_id"] == SESSION_2


def test_recover_refuses_when_the_stale_session_is_still_live_with_zero_mutation(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    package_root, entry_path = package
    stale = _capture(anchors, package_root=package_root, entry_path=entry_path)

    before = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()

    with pytest.raises(TrustRefused, match="stale_session_is_live"):
        _recover(
            anchors,
            package_root=package_root,
            entry_path=entry_path,
            stale_session_is_live=True,
        )

    after = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()
    assert [(str(row["anchor_id"]), str(row["state"])) for row in before] == [
        (str(row["anchor_id"]), str(row["state"])) for row in after
    ]
    assert anchors.active_for_cell(CELL) == stale


def test_recover_refuses_the_same_session_as_anchor_already_current(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    package_root, entry_path = package
    stale = _capture(anchors, package_root=package_root, entry_path=entry_path)

    before = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()

    with pytest.raises(TrustRefused, match="anchor_already_current"):
        _recover(
            anchors,
            package_root=package_root,
            entry_path=entry_path,
            session_id=SESSION,
        )

    after = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()
    assert [(str(row["anchor_id"]), str(row["state"])) for row in before] == [
        (str(row["anchor_id"]), str(row["state"])) for row in after
    ]
    assert anchors.active_for_cell(CELL) == stale


def test_recover_refuses_on_content_drift_with_zero_mutation(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    package_root, entry_path = package
    stale = _capture(anchors, package_root=package_root, entry_path=entry_path)

    drifted_root, drifted_entry = _write_package(tmp_path / "channel-pkg-drifted")
    drifted_entry.write_text("console.log('different!');\n", encoding="utf-8")

    before = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()

    with pytest.raises(TrustRefused, match="new trust decision, not a recovery"):
        _recover(anchors, package_root=drifted_root, entry_path=drifted_entry)

    after = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()
    assert [(str(row["anchor_id"]), str(row["state"])) for row in before] == [
        (str(row["anchor_id"]), str(row["state"])) for row in after
    ]
    assert anchors.active_for_cell(CELL) == stale


def test_recover_refuses_no_active_anchor_to_recover(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path]
) -> None:
    package_root, entry_path = package

    with pytest.raises(TrustRefused, match="no active channel trust anchor"):
        _recover(anchors, package_root=package_root, entry_path=entry_path)


def test_recover_is_idempotent_refusing_a_repeat_for_the_same_session(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    successor = _recover(anchors, package_root=package_root, entry_path=entry_path)

    before = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()
    event_count_before = database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE aggregate_type = 'channel_trust_anchor'"
    ).fetchone()["n"]

    with pytest.raises(TrustRefused, match="anchor_already_current"):
        _recover(anchors, package_root=package_root, entry_path=entry_path)

    after = database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()
    event_count_after = database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE aggregate_type = 'channel_trust_anchor'"
    ).fetchone()["n"]
    assert [(str(row["anchor_id"]), str(row["state"])) for row in before] == [
        (str(row["anchor_id"]), str(row["state"])) for row in after
    ]
    assert event_count_before == event_count_after
    assert anchors.active_for_cell(CELL) == successor


# --------------------------------------------------------------------
# ChannelTrustAnchors.adopt (INFRA-198 blocker 1)
# --------------------------------------------------------------------

# The second visible lane: a NEW cell with no anchor of its own and no
# manual trust event to give it one — the live harness cell.
HARNESS_CELL = "cell-trust-harness"


@pytest.fixture
def seeded_harness_cell(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) "
            "VALUES (?, 'demo', 'active', ?, ?, 'harness', ?, ?)",
            (HARNESS_CELL, PROFILE, SESSION_2, NOW.isoformat(), NOW.isoformat()),
        )


def _adopt(
    anchors: ChannelTrustAnchors,
    *,
    package_root: Path,
    entry_path: Path,
    source_cell_id: str = CELL,
    cell_id: str = HARNESS_CELL,
    profile_alias: str = PROFILE,
    launch_argv_template: list[str] | None = None,
    session_id: str = SESSION_2,
):
    return anchors.adopt(
        source_cell_id=source_cell_id,
        cell_id=cell_id,
        profile_alias=profile_alias,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=(
            _argv(SESSION_2, CONFIG_PATH_2)
            if launch_argv_template is None
            else launch_argv_template
        ),
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        session_id=session_id,
    )


def test_adopt_captures_the_new_cell_and_leaves_the_source_active(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """The one deliberate difference from rebind: adoption COPIES the
    proven material onto a second cell. The source cell — the one the
    operator's manual trust event actually named — keeps its anchor
    active, and the new cell gets a fully proven one of its own."""

    package_root, entry_path = package
    proven = _capture(anchors, package_root=package_root, entry_path=entry_path)

    adopted = _adopt(anchors, package_root=package_root, entry_path=entry_path)

    assert adopted.anchor_id != proven.anchor_id
    assert adopted.cell_id == HARNESS_CELL
    assert adopted.state == "active"
    assert anchors.active_for_cell(HARNESS_CELL) == adopted
    # The source cell is NOT retired — adoption copies, never rotates.
    assert anchors.get(proven.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == proven

    # The proven prompt evidence and trusted launch baseline are carried
    # forward verbatim; only the seat identity is the new lane's.
    assert adopted.prompt_pattern == proven.prompt_pattern
    assert adopted.launch_argv_template == proven.launch_argv_template
    assert adopted.launch_argv_template == tuple(_argv())
    assert adopted.profile_alias == proven.profile_alias
    assert adopted.session_id == SESSION_2
    assert adopted.workspace_uuid == WORKSPACE_2
    assert adopted.surface_uuid == SURFACE_2
    # Content facts are the re-measured ones, equal to the proven anchor's.
    assert adopted.canonical_entry_path == str(entry_path)
    assert adopted.entry_sha256 == proven.entry_sha256
    assert adopted.dist_tree_sha256 == proven.dist_tree_sha256
    assert adopted.manifest_name == proven.manifest_name
    assert adopted.manifest_version == proven.manifest_version
    assert adopted.entry_owner_uid == proven.entry_owner_uid

    # No retirement event: exactly one capture and one adoption.
    assert _anchor_event_types(database) == [
        "channel_trust_anchor.captured",
        "channel_trust_anchor.adopted",
    ]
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
    assert payload["cell_id"] == HARNESS_CELL
    assert payload["source_cell_id"] == CELL
    assert payload["predecessor_anchor_id"] == proven.anchor_id


def test_adopt_refuses_a_predecessor_with_prompt_evidence_pending(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """An anchor whose trust is not fully proven is never carried onto a
    second cell — exactly rebind's rule."""

    package_root, entry_path = package
    _capture(
        anchors, package_root=package_root, entry_path=entry_path, prompt_pattern=None
    )
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="not yet fully proven"):
        _adopt(anchors, package_root=package_root, entry_path=entry_path)

    assert _anchor_rows(database) == before
    assert anchors.active_for_cell(HARNESS_CELL) is None
    assert _anchor_event_types(database) == ["channel_trust_anchor.captured"]


def test_adopt_refuses_a_re_measured_content_drift_with_zero_mutation(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """Every fact is re-measured from disk at adoption time. A build
    rewritten under the trusted path is a new trust decision, not
    something the operator's one manual event proved."""

    package_root, entry_path = package
    proven = _capture(anchors, package_root=package_root, entry_path=entry_path)
    entry_path.write_text("console.log('different!');\n", encoding="utf-8")
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="new trust decision"):
        _adopt(anchors, package_root=package_root, entry_path=entry_path)

    assert _anchor_rows(database) == before
    assert anchors.active_for_cell(HARNESS_CELL) is None
    assert anchors.get(proven.anchor_id).state == "active"
    assert _anchor_event_types(database) == ["channel_trust_anchor.captured"]


@pytest.mark.parametrize(
    "drifted_argv",
    [
        pytest.param(
            _drift_argv(lambda a: [*a, "--verbose"]), id="extra-flag-appended"
        ),
        pytest.param(
            _drift_argv(
                lambda a: [t for t in a if t != "--dangerously-skip-permissions"]
            ),
            id="fixed-flag-dropped",
        ),
        pytest.param(
            _argv(SESSION_3, CONFIG_PATH_2), id="session-uuid-slot-is-another-session"
        ),
        pytest.param(
            _argv(SESSION_2, CONFIG_PATH_3), id="config-path-is-another-sessions"
        ),
        pytest.param(
            _drift_argv(lambda a: [*a[:1], "--verbose", *a[2:]]),
            id="unrelated-flag-in-the-session-selector-slot",
        ),
        pytest.param(
            _drift_argv(lambda a: [*a[:3], "--resume", *a[4:]]),
            id="session-selector-substituted-for-an-unrelated-flag",
        ),
        pytest.param([], id="empty-argv"),
    ],
)
def test_adopt_refuses_launch_argument_drift_with_zero_mutation(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    drifted_argv: list[str],
) -> None:
    """The adopting lane's argv may differ from the trusted template
    only at the two bounded session slots; anything else would make
    drift the new trusted baseline."""

    package_root, entry_path = package
    proven = _capture(anchors, package_root=package_root, entry_path=entry_path)
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="trusted launch template"):
        _adopt(
            anchors,
            package_root=package_root,
            entry_path=entry_path,
            launch_argv_template=drifted_argv,
        )

    assert _anchor_rows(database) == before
    assert anchors.active_for_cell(HARNESS_CELL) is None
    assert anchors.active_for_cell(CELL) == proven
    assert _anchor_event_types(database) == ["channel_trust_anchor.captured"]


# --------------------------------------------------------------------
# The bounded session-selector slot (INFRA-198 blocker 1, observed live
# 2026-09-01): the proven anchor was captured from a RESUMED seat
# (``claude --resume <uuid>``) while the adopting harness seat was a
# genuinely NEW one (``claude --session-id <uuid>``). Both argv were
# otherwise token-for-token identical, so adoption refused on a single
# flag that names the very same seat composition.
# --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("template_argv", "adopting_argv"),
    [
        pytest.param(
            _resume_argv(),
            _argv(SESSION_2, CONFIG_PATH_2),
            id="proven-resume-adopting-session-id",
        ),
        pytest.param(
            _argv(),
            _resume_argv(SESSION_2, CONFIG_PATH_2),
            id="proven-session-id-adopting-resume",
        ),
    ],
)
def test_adopt_accepts_either_session_selector_before_the_uuid_slot(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    template_argv: list[str],
    adopting_argv: list[str],
) -> None:
    """``--resume`` and ``--session-id`` are the two Hermes-owned ways
    to name one seat's session over an otherwise identical launch
    composition, so either may stand for the other at the slot that
    immediately precedes the session UUID — in both directions. The
    adopted anchor still persists the PROVEN template verbatim, so the
    selector the adopting seat happened to use never becomes the new
    baseline."""

    package_root, entry_path = package
    proven = _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=template_argv,
    )

    adopted = _adopt(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=adopting_argv,
    )

    assert adopted.cell_id == HARNESS_CELL
    assert adopted.state == "active"
    assert adopted.session_id == SESSION_2
    assert adopted.launch_argv_template == tuple(template_argv)
    assert adopted.prompt_pattern == proven.prompt_pattern
    assert anchors.get(proven.anchor_id).state == "active"
    assert _anchor_event_types(database) == [
        "channel_trust_anchor.captured",
        "channel_trust_anchor.adopted",
    ]


def test_adopt_accepts_managed_prompt_across_runtime_generations(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """The managed Fable prompt advances independently of plugin trust."""

    package_root, entry_path = package
    prompts: list[Path] = []
    for index, sha in enumerate(("a" * 40, "b" * 40)):
        prompt = tmp_path / "runtimes" / sha / "prompts" / "claude-lead.md"
        prompt.parent.mkdir(parents=True)
        prompt.write_text(f"lead prompt version {index}\n", encoding="utf-8")
        prompts.append(prompt)
    (tmp_path / "runtimes" / "ACTIVE").write_text(
        str(prompts[1].parents[1]), encoding="utf-8"
    )
    template = [
        *_argv()[:4],
        "--append-system-prompt-file",
        str(prompts[0]),
        *_argv()[4:],
    ]
    adopting = [
        *_argv(SESSION_2, CONFIG_PATH_2)[:4],
        "--append-system-prompt-file",
        str(prompts[1]),
        *_argv(SESSION_2, CONFIG_PATH_2)[4:],
    ]
    _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=template,
    )

    adopted = _adopt(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=adopting,
    )

    assert adopted.session_id == SESSION_2
    assert adopted.launch_argv_template == tuple(template)


def test_adopt_accepts_prompt_from_prior_runtime_after_activation_advances(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    package_root, entry_path = package
    prompts = [
        tmp_path / "runtimes" / sha / "prompts" / "claude-lead.md"
        for sha in ("a" * 40, "b" * 40, "c" * 40)
    ]
    for prompt in prompts:
        prompt.parent.mkdir(parents=True)
        prompt.write_text("lead prompt\n", encoding="utf-8")
    (tmp_path / "runtimes" / "ACTIVE").write_text(
        str(prompts[2].parents[1]), encoding="utf-8"
    )
    template = [
        *_argv()[:4],
        "--append-system-prompt-file",
        str(prompts[0]),
        *_argv()[4:],
    ]
    adopting = [
        *_argv(SESSION_2, CONFIG_PATH_2)[:4],
        "--append-system-prompt-file",
        str(prompts[1]),
        *_argv(SESSION_2, CONFIG_PATH_2)[4:],
    ]
    _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=template,
    )

    adopted = _adopt(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=adopting,
    )

    assert adopted.session_id == SESSION_2


# A launch line whose session selector is NOT the token before the
# session UUID: ``--resume`` here consumes a plain word. Swapping it
# for ``--session-id`` is exactly the flag substitution the bounded
# rule must keep refusing.
_SELECTOR_AWAY_TEMPLATE = [
    "claude",
    "--session-id",
    SESSION,
    "--resume",
    "latest",
    "--mcp-config",
    CONFIG_PATH,
    "--dangerously-load-development-channels",
    CHANNEL_ENTRY,
]
_SELECTOR_AWAY_ADOPTING = [
    "claude",
    "--session-id",
    SESSION_2,
    "--session-id",
    "latest",
    "--mcp-config",
    CONFIG_PATH_2,
    "--dangerously-load-development-channels",
    CHANNEL_ENTRY,
]


def test_adopt_refuses_a_session_selector_swap_away_from_the_uuid_slot(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """The selector substitution is legal ONLY where the flag is
    immediately consuming the session UUID. The same two flags swapped
    anywhere else in the argv are ordinary drift and still refuse — that
    pairing requirement is what keeps this from being a general
    flag-substitution hole."""

    package_root, entry_path = package
    proven = _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=_SELECTOR_AWAY_TEMPLATE,
    )
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="trusted launch template"):
        _adopt(
            anchors,
            package_root=package_root,
            entry_path=entry_path,
            launch_argv_template=_SELECTOR_AWAY_ADOPTING,
        )

    assert _anchor_rows(database) == before
    assert anchors.active_for_cell(HARNESS_CELL) is None
    assert anchors.active_for_cell(CELL) == proven
    assert _anchor_event_types(database) == ["channel_trust_anchor.captured"]


def test_adopt_refuses_when_the_target_cell_already_has_an_active_anchor(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """At most one active anchor per cell still holds: adoption only
    ever fills a cell that has none, never silently replaces a trust
    decision the target cell already carries."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    existing = _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        cell_id=HARNESS_CELL,
    )
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="already has an active channel trust"):
        _adopt(anchors, package_root=package_root, entry_path=entry_path)

    assert _anchor_rows(database) == before
    assert anchors.active_for_cell(HARNESS_CELL) == existing
    assert _anchor_event_types(database) == [
        "channel_trust_anchor.captured",
        "channel_trust_anchor.captured",
    ]


# --------------------------------------------------------------------
# ChannelTrustAnchors.proven_source_cell — which cell's anchor may be
# the adoption source (INFRA-198 blocker 1, observed live 2026-09-01:
# the harness anchor of an already-retired ``failed`` cell was chosen).
# --------------------------------------------------------------------

# The adopting cell in these cases: it holds no anchor of its own, so
# it is only ever the exclusion.
ADOPTING_CELL = "cell-trust-adopting"
DEAD_CELL = "cell-trust-dead"


def _seed_cell(
    database: Database,
    cell_id: str,
    *,
    state: str,
    lane_role: str,
    project_key: str = "demo",
    session_id: str = SESSION,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cell_id,
                project_key,
                state,
                PROFILE,
                session_id,
                lane_role,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def test_proven_source_cell_prefers_live_anchor_then_uses_failed_fallback(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """Prefer a live holder, but retain its proven build trust after
    the process dies so an unchanged replacement can start unattended."""

    package_root, entry_path = package
    _seed_cell(database, CELL, state="active", lane_role="development")
    _seed_cell(database, DEAD_CELL, state="failed", lane_role="development")
    _seed_cell(database, ADOPTING_CELL, state="active", lane_role="harness")
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    _capture(
        anchors, package_root=package_root, entry_path=entry_path, cell_id=DEAD_CELL
    )

    assert (
        anchors.proven_source_cell("demo", exclude_cell_id=ADOPTING_CELL) == CELL
    )
    assert anchors.proven_source_cell("demo", exclude_cell_id=CELL) == DEAD_CELL


def test_proven_source_cell_prefers_a_development_cell_over_a_harness_cell(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    seeded_cell: None,
    seeded_harness_cell: None,
) -> None:
    """Both lanes alive, both anchors fully proven: the development
    lane wins, because that is where the operator's one manual trust
    decision is actually made. The harness anchor here is the newer of
    the two, so recency alone would have picked it."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    _capture(
        anchors, package_root=package_root, entry_path=entry_path, cell_id=HARNESS_CELL
    )

    assert anchors.proven_source_cell("demo", exclude_cell_id=ADOPTING_CELL) == CELL


# --------------------------------------------------------------------
# INFRA-187 (reopened, observed live 2026-09-02): a brand-new project's
# FIRST cell can, by definition, have no same-project sibling to adopt
# from -- ``proven_source_cell`` widens to a proven anchor held by an
# active cell of ANOTHER project only when the same-project search
# comes up empty. ``adopt`` itself is untouched: it re-measures and
# compares every program-identity fact regardless of which project the
# source cell belongs to, so the cross-project widening decides
# nothing on its own.
# --------------------------------------------------------------------

# The project a brand-new cell was just configured under -- no siblings
# of its own anywhere.
NEW_PROJECT = "harness-lab"
NEW_PROJECT_CELL = "cell-trust-new-project"
# A second project holding its own proven anchor, used to prove
# same-project preference beats cross-project regardless of lane or
# recency.
OTHER_PROJECT = "other-project"
OTHER_PROJECT_CELL = "cell-trust-other-project"


def test_new_project_cell_inherits_trust_from_an_unchanged_build(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """Observed live 2026-09-02: the first Fable cell of newly
    configured project ``harness-lab`` launched on the SAME unchanged
    hermes-control build as every proven cell of ``agent-orchestration``
    yet the trust gate refused, because ``proven_source_cell`` only ever
    considered siblings of the SAME project and a brand-new project has
    none. With no siblings of its own, project B's first cell now
    adopts project A's proven anchor: A's anchor stays active, and B's
    new anchor persists A's argv template verbatim."""

    package_root, entry_path = package
    _seed_cell(database, CELL, state="active", lane_role="development")
    _seed_cell(
        database,
        NEW_PROJECT_CELL,
        state="active",
        lane_role="development",
        project_key=NEW_PROJECT,
        session_id=SESSION_2,
    )
    proven = _capture(anchors, package_root=package_root, entry_path=entry_path)

    source_cell_id = anchors.proven_source_cell(
        NEW_PROJECT, exclude_cell_id=NEW_PROJECT_CELL
    )
    assert source_cell_id == CELL

    adopted = anchors.adopt(
        source_cell_id=source_cell_id,
        cell_id=NEW_PROJECT_CELL,
        profile_alias=PROFILE,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=_argv(SESSION_2, CONFIG_PATH_2),
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        session_id=SESSION_2,
    )

    assert adopted.cell_id == NEW_PROJECT_CELL
    assert adopted.state == "active"
    assert anchors.get(proven.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == proven
    assert adopted.launch_argv_template == proven.launch_argv_template
    assert adopted.launch_argv_template == tuple(_argv())
    assert adopted.prompt_pattern == proven.prompt_pattern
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
    assert payload["source_cell_id"] == CELL
    assert payload["source_project_key"] == "demo"


def test_same_project_source_still_wins_over_another_project(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """A same-project sibling wins even when it is the LESS-preferred
    lane and the OLDER anchor -- the outer same-project-first tier
    dominates the inner development/newest tiebreak that only applies
    within one project. Cross-project adoption exists solely to give a
    project's first cell SOME source, never to outrank a source the
    adopting cell's own project already has."""

    package_root, entry_path = package
    _seed_cell(database, CELL, state="active", lane_role="harness")
    _seed_cell(
        database,
        OTHER_PROJECT_CELL,
        state="active",
        lane_role="development",
        project_key=OTHER_PROJECT,
        session_id=SESSION_2,
    )
    _seed_cell(
        database,
        ADOPTING_CELL,
        state="active",
        lane_role="development",
        session_id=SESSION_3,
    )
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    later_anchors = ChannelTrustAnchors(
        database,
        events=EventStore(database),
        now=lambda: datetime(2026, 8, 30, 13, tzinfo=UTC),
    )
    _capture(
        later_anchors,
        package_root=package_root,
        entry_path=entry_path,
        cell_id=OTHER_PROJECT_CELL,
    )

    assert (
        anchors.proven_source_cell("demo", exclude_cell_id=ADOPTING_CELL) == CELL
    )


def test_cross_project_source_refuses_on_any_changed_build_fact(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """Widening the SOURCE selection across projects never loosens
    ``adopt``'s acceptance rule: a cross-project candidate whose build
    no longer matches -- an entry rewrite, a manifest edit, or launch
    argv drift -- still refuses with zero rows written, exactly as a
    same-project mismatch would."""

    package_root, entry_path = package
    _seed_cell(database, CELL, state="active", lane_role="development")
    _seed_cell(
        database,
        NEW_PROJECT_CELL,
        state="active",
        lane_role="development",
        project_key=NEW_PROJECT,
        session_id=SESSION_2,
    )
    proven = _capture(anchors, package_root=package_root, entry_path=entry_path)
    # A build rewritten under the trusted path after the proof.
    entry_path.write_text("console.log('different!');\n", encoding="utf-8")
    before = _anchor_rows(database)

    source_cell_id = anchors.proven_source_cell(
        NEW_PROJECT, exclude_cell_id=NEW_PROJECT_CELL
    )
    assert source_cell_id == CELL

    with pytest.raises(TrustRefused, match="new trust decision"):
        anchors.adopt(
            source_cell_id=source_cell_id,
            cell_id=NEW_PROJECT_CELL,
            profile_alias=PROFILE,
            entry_path=entry_path,
            package_root=package_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=_argv(SESSION_2, CONFIG_PATH_2),
            workspace_uuid=WORKSPACE_2,
            surface_uuid=SURFACE_2,
            session_id=SESSION_2,
        )

    assert _anchor_rows(database) == before
    assert anchors.active_for_cell(NEW_PROJECT_CELL) is None
    assert anchors.get(proven.anchor_id).state == "active"

    with pytest.raises(TrustRefused, match="trusted launch template"):
        anchors.adopt(
            source_cell_id=source_cell_id,
            cell_id=NEW_PROJECT_CELL,
            profile_alias=PROFILE,
            entry_path=entry_path,
            package_root=package_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=[*_argv(SESSION_2, CONFIG_PATH_2), "--verbose"],
            workspace_uuid=WORKSPACE_2,
            surface_uuid=SURFACE_2,
            session_id=SESSION_2,
        )

    assert _anchor_rows(database) == before
    assert anchors.active_for_cell(NEW_PROJECT_CELL) is None


def test_cross_project_source_requires_bound_prompt_not_live_process(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """A proven build survives its process; incomplete manual prompt
    evidence still never becomes an adoption source."""

    package_root, entry_path = package
    _seed_cell(
        database,
        NEW_PROJECT_CELL,
        state="active",
        lane_role="development",
        project_key=NEW_PROJECT,
        session_id=SESSION_2,
    )

    # A dead holding cell in the other project: its anchor is fully
    # proven but the cell itself is torn down.
    _seed_cell(database, DEAD_CELL, state="failed", lane_role="development")
    dead_anchor = _capture(
        anchors, package_root=package_root, entry_path=entry_path, cell_id=DEAD_CELL
    )
    assert (
        anchors.proven_source_cell(NEW_PROJECT, exclude_cell_id=NEW_PROJECT_CELL)
        == DEAD_CELL
    )

    anchors.retire(dead_anchor.anchor_id)

    # A live holding cell whose manual prompt evidence is incomplete is
    # still not proven and therefore cannot be selected.
    _seed_cell(database, CELL, state="active", lane_role="development")
    _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        prompt_pattern=None,
    )
    assert (
        anchors.proven_source_cell(NEW_PROJECT, exclude_cell_id=NEW_PROJECT_CELL)
        is None
    )


# --------------------------------------------------------------------
# Cross-project source + Hermes-selected profile switch, together
# (ran live 2026-09-03, no unit test): INFRA-187's cross-project
# widening and Sol correction 531484d2's ``_selected_replacement``
# proof are independent rules that compose on the very same ``adopt``
# call. ``_selected_replacement`` is checked against the ADOPTING
# cell's own seat, never the (possibly cross-project) source cell's,
# so the durable-selection proof must be seated for the adopting cell.
# --------------------------------------------------------------------


def test_adopt_carries_cross_project_trust_to_the_hermes_selected_replacement_profile(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """The source cell's proven anchor lives in a different project than
    the adopting cell (INFRA-187 widening) AND the adopting cell's
    durable seat selected a different profile than the predecessor's
    (Sol correction 531484d2). Both are honored together: the anchor
    carries the predecessor's content, prompt, and launch template
    forward verbatim under the Hermes-selected profile, the source
    anchor is untouched, and the adopted event payload records both the
    cross-project source and the durable selection evidence."""

    package_root, entry_path = package
    _seed_cell(database, CELL, state="active", lane_role="development")
    _seed_cell(
        database,
        NEW_PROJECT_CELL,
        state="active",
        lane_role="development",
        project_key=NEW_PROJECT,
        session_id=SESSION_2,
    )
    proven = _capture(anchors, package_root=package_root, entry_path=entry_path)
    # The durable selection proof must be seated for the ADOPTING cell
    # — _selected_replacement never looks at the source cell's seat.
    seat = _seat_replacement(database, cell_id=NEW_PROJECT_CELL)

    adopted = anchors.adopt(
        source_cell_id=CELL,
        cell_id=NEW_PROJECT_CELL,
        profile_alias=SELECTED_PROFILE,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=_argv(SESSION_2, CONFIG_PATH_2),
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        session_id=SESSION_2,
    )

    assert adopted.cell_id == NEW_PROJECT_CELL
    assert adopted.state == "active"
    assert anchors.active_for_cell(NEW_PROJECT_CELL) == adopted
    assert adopted.profile_alias == SELECTED_PROFILE
    assert adopted.launch_argv_template == proven.launch_argv_template
    assert adopted.launch_argv_template == tuple(_argv())
    assert adopted.prompt_pattern == proven.prompt_pattern
    assert adopted.entry_sha256 == proven.entry_sha256
    # The source anchor is never retired — adoption copies, never
    # rotates — even when it crosses a project boundary.
    assert anchors.get(proven.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == proven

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
    assert payload["profile_alias"] == SELECTED_PROFILE
    assert payload["predecessor_profile_alias"] == PROFILE
    assert payload["selected_binding_id"] == seat.binding_id
    intent_row = database.execute(
        "SELECT intent_id FROM cmux_activation_intents WHERE binding_id = ?",
        (seat.binding_id,),
    ).fetchone()
    assert payload["selected_intent_id"] == str(intent_row["intent_id"])
    assert payload["source_cell_id"] == CELL
    assert payload["source_project_key"] == "demo"


def test_adopt_refuses_a_cross_project_profile_the_durable_seat_did_not_select(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
) -> None:
    """Same cross-project source, but no durable Hermes selection was
    ever seated for the adopting cell's seat. Cross-project widening
    (INFRA-187) never loosens the same-cell profile-switch proof (Sol
    correction 531484d2): the switch refuses with zero mutation exactly
    as a same-project one would, and the source anchor is untouched."""

    package_root, entry_path = package
    _seed_cell(database, CELL, state="active", lane_role="development")
    _seed_cell(
        database,
        NEW_PROJECT_CELL,
        state="active",
        lane_role="development",
        project_key=NEW_PROJECT,
        session_id=SESSION_2,
    )
    proven = _capture(anchors, package_root=package_root, entry_path=entry_path)
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="Harness-selected replacement binding"):
        anchors.adopt(
            source_cell_id=CELL,
            cell_id=NEW_PROJECT_CELL,
            profile_alias=SELECTED_PROFILE,
            entry_path=entry_path,
            package_root=package_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=_argv(SESSION_2, CONFIG_PATH_2),
            workspace_uuid=WORKSPACE_2,
            surface_uuid=SURFACE_2,
            session_id=SESSION_2,
        )

    assert _anchor_rows(database) == before
    assert anchors.active_for_cell(NEW_PROJECT_CELL) is None
    assert anchors.get(proven.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == proven
    assert _anchor_event_types(database) == ["channel_trust_anchor.captured"]


def test_gate_still_refuses_anchor_present_for_a_cell_with_no_anchor(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
    seeded_harness_cell: None,
) -> None:
    """No implicit project-wide fallback was introduced: a fully proven
    active anchor on a SIBLING cell of the same project does not make
    the anchorless cell pass. Adoption is an explicit step; a read path
    never mints trust as a side effect."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    gate, confirm, read_screen = _make_gate(database, events, anchors, control)

    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        cell_id=HARNESS_CELL,
        session_id=SESSION_2,
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        argv=_argv(SESSION_2, CONFIG_PATH_2),
    )

    assert result.anchor_id is None
    _assert_refused(result, control, confirm, first_failure="anchor_present")
    assert read_screen.calls == 0


def test_gate_auto_confirms_a_rebound_anchor_for_the_new_identity(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
    tmp_path: Path,
) -> None:
    """End-to-end mirror of the existing full-match gate tests: after a
    rebind, the gate auto-confirms against the successor at the new
    seat identity — the rebind is not merely a database row, it is the
    thing that lets the fail-closed gate below it keep working."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")

    successor = anchors.rebind(
        cell_id=CELL,
        profile_alias=PROFILE,
        entry_path=rotated_entry,
        package_root=rotated_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=_argv(SESSION_2, CONFIG_PATH_2),
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        session_id=SESSION_2,
    )

    screen_text = f"...\n{DIALOG_TEXT}\n"
    gate, confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=screen_text
    )
    result = _evaluate(
        gate,
        entry_path=rotated_entry,
        package_root=rotated_root,
        session_id=SESSION_2,
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        argv=_argv(SESSION_2, CONFIG_PATH_2),
        screen_text=screen_text,
    )

    assert result.confirmed is True
    assert result.anchor_id == successor.anchor_id
    assert confirm.calls == 1


# --------------------------------------------------------------------
# ChannelTrustGate.evaluate — full match
# --------------------------------------------------------------------


def test_gate_full_match_confirms_once_and_records_receipt(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    anchor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    screen_text = f"...\n{DIALOG_TEXT}\n"
    gate, confirm, read_screen = _make_gate(
        database, events, anchors, control, screen_text=screen_text
    )

    result = _evaluate(
        gate, entry_path=entry_path, package_root=package_root, screen_text=screen_text
    )

    assert result.confirmed is True
    assert result.anchor_id == anchor.anchor_id
    assert confirm.calls == 1
    # The one live read is the last-moment verify at the keypress
    # boundary (Sol correction a9cc6d5f packet 3); the supplied
    # screen_text served only the initial evaluation.
    assert read_screen.calls == 1
    assert result.receipt_operation_id is not None
    operation = control.get(result.receipt_operation_id)
    assert operation.kind == "channel.auto_confirmed"
    assert operation.result["anchor_id"] == anchor.anchor_id

    # The durable claim is recorded BEFORE the completion receipt and
    # binds the exact anchor + workspace + surface + launch session.
    rows = database.execute(
        "SELECT kind, dedup_key FROM control_operations ORDER BY rowid ASC"
    ).fetchall()
    assert [str(row["kind"]) for row in rows] == [
        "channel.confirm_claimed",
        "channel.auto_confirmed",
    ]
    assert str(rows[0]["dedup_key"]) == (
        f"channel.confirm:{anchor.anchor_id}:{WORKSPACE}:{SURFACE}:{SESSION}"
    )


def test_gate_reads_the_screen_when_no_text_is_supplied(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    screen_text = f"...\n{DIALOG_TEXT}\n"
    gate, confirm, read_screen = _make_gate(
        database, events, anchors, control, screen_text=screen_text
    )

    result = _evaluate(gate, entry_path=entry_path, package_root=package_root)

    assert result.confirmed is True
    # One read for the initial evaluation, one for the last-moment
    # verify immediately before the Enter (Sol correction a9cc6d5f
    # packet 3).
    assert read_screen.calls == 2
    assert confirm.calls == 1


# --------------------------------------------------------------------
# ChannelTrustGate.evaluate — fail-closed mismatches
# --------------------------------------------------------------------


def _assert_refused(
    result, control: ControlOperations, confirm: _Confirm, *, first_failure: str
) -> None:
    assert result.confirmed is False
    assert result.first_failure == first_failure
    assert confirm.calls == 0
    assert result.receipt_operation_id is not None
    operation = control.get(result.receipt_operation_id)
    assert operation.kind == "channel.approval_required"
    assert operation.reason is not None
    assert operation.reason.startswith("CHANNEL CONFIRMATION REQUIRED")
    assert operation.result["first_failure"] == first_failure


def test_gate_missing_anchor_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    result = _evaluate(gate, entry_path=entry_path, package_root=package_root)

    assert result.anchor_id is None
    _assert_refused(result, control, confirm, first_failure="anchor_present")


def test_gate_prompt_evidence_pending_refuses_before_screen_read(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(
        anchors, package_root=package_root, entry_path=entry_path, prompt_pattern=None
    )
    gate, confirm, read_screen = _make_gate(database, events, anchors, control)

    result = _evaluate(gate, entry_path=entry_path, package_root=package_root)

    _assert_refused(result, control, confirm, first_failure="prompt_evidence_pending")
    assert read_screen.calls == 0


def test_gate_symlink_substitution_of_entry_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    real_target = tmp_path / "elsewhere.js"
    real_target.write_text("evil\n", encoding="utf-8")
    entry_path.unlink()
    entry_path.symlink_to(real_target)
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    result = _evaluate(gate, entry_path=entry_path, package_root=package_root)

    _assert_refused(result, control, confirm, first_failure="canonical_path")
    # A same-session refusal (an ordinary build change, not a
    # rotation) stashes nothing beyond ``first_failure`` -- the
    # INFRA-263 stale-anchor evidence is never stashed for this shape.
    stashed = control.get(result.receipt_operation_id).result
    assert stashed == {"first_failure": "canonical_path"}


def test_gate_stashes_stale_anchor_evidence_for_a_rotation_replacements_refusal(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    """INFRA-263: a managed rotation's replacement seat facing the
    RETIRED session's still-active anchor refuses on ``canonical_path``
    (a generation bump moved the entry) rather than ``anchor_present``
    -- an anchor exists, it just does not name this session any more.
    That refusal is exactly as real a trust event as ``anchor_present``
    once the operator confirms visibly, so the gate stashes the same
    evidence PLUS the stale anchor's own id."""

    package_root, entry_path = package
    stale_anchor = _capture(anchors, package_root=package_root, entry_path=entry_path)

    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    result = _evaluate(
        gate,
        entry_path=rotated_entry,
        package_root=rotated_root,
        session_id=SESSION_2,
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        argv=_argv(SESSION_2, CONFIG_PATH_2),
        screen_text=f"...\n{DIALOG_TEXT}\n",
    )

    _assert_refused(result, control, confirm, first_failure="canonical_path")
    assert result.anchor_id == stale_anchor.anchor_id
    stashed = control.get(result.receipt_operation_id).result
    assert stashed["stale_anchor_id"] == stale_anchor.anchor_id
    assert stashed["session_id"] == SESSION_2
    assert stashed["entry_path"] == str(rotated_entry)
    assert stashed["package_root"] == str(rotated_root)
    assert stashed["launch_argv"] == _argv(SESSION_2, CONFIG_PATH_2)
    assert stashed["screen"] == f"...\n{DIALOG_TEXT}\n"
    assert stashed["entry_sha256"] == hashlib.sha256(
        rotated_entry.read_bytes()
    ).hexdigest()
    assert stashed["dist_tree_sha256"] == _expected_dist_tree_sha256(rotated_root)


def test_gate_owner_uid_mismatch_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    anchor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE channel_trust_anchors SET entry_owner_uid = ? "
            "WHERE anchor_id = ?",
            (anchor.entry_owner_uid + 1, anchor.anchor_id),
        )
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    result = _evaluate(gate, entry_path=entry_path, package_root=package_root)

    _assert_refused(result, control, confirm, first_failure="owner_uid")


def test_gate_entry_content_drift_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    entry_path.write_text("console.log('tampered');\n", encoding="utf-8")
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    result = _evaluate(gate, entry_path=entry_path, package_root=package_root)

    _assert_refused(result, control, confirm, first_failure="entry_sha256")


def test_gate_dist_tree_drift_extra_file_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    (package_root / "dist" / "extra.js").write_text("// smuggled\n", encoding="utf-8")
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    result = _evaluate(gate, entry_path=entry_path, package_root=package_root)

    _assert_refused(result, control, confirm, first_failure="dist_tree_sha256")


def test_gate_manifest_drift_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    (package_root / "package.json").write_text(
        json.dumps({"name": "hermes-control-channel", "version": "9.9.9"}),
        encoding="utf-8",
    )
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    result = _evaluate(gate, entry_path=entry_path, package_root=package_root)

    # The manifest rewrite also changes the dist-tree digest (package.json
    # is itself packaged content), so the digest check catches it first —
    # proving the digest really does cover the whole tree, not just the
    # entry file.
    _assert_refused(result, control, confirm, first_failure="dist_tree_sha256")


def test_gate_argv_extra_flag_drift_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    drifted_argv = [*_argv(), "--verbose"]
    result = _evaluate(
        gate, entry_path=entry_path, package_root=package_root, argv=drifted_argv
    )

    _assert_refused(result, control, confirm, first_failure="argv_template_match")


def test_gate_second_channel_flag_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    drifted_argv = [
        *_argv(),
        "--channels",
        "plugin:fakechat@claude-plugins-official",
    ]
    result = _evaluate(
        gate, entry_path=entry_path, package_root=package_root, argv=drifted_argv
    )

    _assert_refused(result, control, confirm, first_failure="channel_entry_single")


def test_gate_session_uuid_token_mismatch_vs_binding_session_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    # Same shape as the template, but the session-UUID slot now carries a
    # *different* (still well-formed) session id than the binding.
    drifted_argv = _argv(session_id=OTHER_UUID, config_path=CONFIG_PATH)
    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        argv=drifted_argv,
        session_id=SESSION,
    )

    _assert_refused(result, control, confirm, first_failure="argv_template_match")


def test_gate_workspace_mismatch_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        workspace_uuid=OTHER_UUID,
    )

    _assert_refused(result, control, confirm, first_failure="workspace_uuid")


def test_gate_prompt_zero_matches_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text="nothing interesting on this screen",
    )

    _assert_refused(result, control, confirm, first_failure="prompt_match")


def test_gate_prompt_two_matches_refuses(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    screen_text = f"{DIALOG_TEXT}\n...\n{DIALOG_TEXT}"
    result = _evaluate(
        gate, entry_path=entry_path, package_root=package_root, screen_text=screen_text
    )

    _assert_refused(result, control, confirm, first_failure="prompt_match")


def test_gate_never_raises_on_a_thoroughly_broken_measurement(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """Exception-safety: the entry file vanishing between capture and
    evaluation (a raw ``FileNotFoundError`` from ``stat``/``read_bytes``)
    is a refusal, never a raised exception."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    entry_path.unlink()
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    result = _evaluate(gate, entry_path=entry_path, package_root=package_root)

    _assert_refused(result, control, confirm, first_failure="owner_uid")


# --------------------------------------------------------------------
# Sol correction b4b545f3 packet 4 — fixed prompt matcher and the
# at-most-once durable confirmation claim.
# --------------------------------------------------------------------

# Broad, partial, and look-alike prompt patterns: none of these is the
# fixed normalized matcher shape, so none may ever authorize Enter.
REJECTED_PROMPT_PATTERNS = (
    r".*",  # broad
    r"[\s\S]+",  # broad: exactly one greedy whole-screen match
    re.escape("Enter to confirm"),  # partial: never names the channel
    PROMPT_GAP.join(  # partial: gaps, but no channel-entry segment
        (
            re.escape("Loading development channels"),
            re.escape("Enter to confirm"),
        )
    ),
    PROMPT_PATTERN.replace(  # look-alike: unescaped metacharacter
        re.escape(CHANNEL_ENTRY), "server:hermes.control"
    ),
    r"Do you trust the files in this folder\?",  # legacy arbitrary regex
    "(unterminated[",  # legacy invalid regex: fail closed, never crash
)


@pytest.mark.parametrize("pattern", REJECTED_PROMPT_PATTERNS)
def test_capture_refuses_broad_partial_and_lookalike_prompt_patterns(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path], pattern: str
) -> None:
    package_root, entry_path = package

    with pytest.raises(TrustRefused, match="fixed normalized"):
        _capture(
            anchors,
            package_root=package_root,
            entry_path=entry_path,
            prompt_pattern=pattern,
        )


def test_gate_legacy_or_lookalike_prompt_rows_fail_closed_without_enter(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """A stored row that is not the fixed normalized matcher (the live
    legacy anchor's bound prompt included) refuses closed at evaluation
    — zero keypresses, never a crash."""

    package_root, entry_path = package
    anchor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    gate, confirm, _ = _make_gate(database, events, anchors, control)
    screen_text = f"...\n{DIALOG_TEXT}\n"

    for pattern in REJECTED_PROMPT_PATTERNS:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE channel_trust_anchors SET prompt_pattern = ? "
                "WHERE anchor_id = ?",
                (pattern, anchor.anchor_id),
            )
        result = _evaluate(
            gate,
            entry_path=entry_path,
            package_root=package_root,
            screen_text=screen_text,
        )
        assert result.confirmed is False
        assert result.first_failure == "prompt_matcher_fixed"
    assert confirm.calls == 0


def test_gate_interleaved_and_repeated_evaluations_press_enter_at_most_once(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """The durable claim lands BEFORE the keypress: an evaluation that
    interleaves during the external action, and every repeat after it,
    refuses without a second Enter."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    screen_text = f"...\n{DIALOG_TEXT}\n"
    inner_gate, inner_confirm, _ = _make_gate(database, events, anchors, control)
    presses: list[str] = []
    inner_verdicts = []

    def press_and_interleave() -> None:
        presses.append("enter")
        inner_verdicts.append(
            _evaluate(
                inner_gate,
                entry_path=entry_path,
                package_root=package_root,
                screen_text=screen_text,
            )
        )

    outer_gate = ChannelTrustGate(
        database,
        events,
        anchors,
        control,
        _ReadScreen(screen_text),
        press_and_interleave,
    )
    result = _evaluate(
        outer_gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=screen_text,
    )

    assert result.confirmed is True
    assert presses == ["enter"]
    assert inner_confirm.calls == 0
    [inner] = inner_verdicts
    assert inner.confirmed is False
    assert inner.first_failure == "confirm_already_claimed"

    repeat = _evaluate(
        outer_gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=screen_text,
    )
    assert repeat.confirmed is False
    assert repeat.first_failure == "confirm_already_claimed"
    assert presses == ["enter"]


class _ClaimRecordingFails(ControlOperations):
    """The durable claim store refuses; everything else records."""

    def record(self, *, kind: str, **kwargs):  # type: ignore[override]
        if kind == "channel.confirm_claimed":
            raise RuntimeError("durable claim store is down")
        return super().record(kind=kind, **kwargs)


def test_gate_claim_record_failure_presses_nothing(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    failing = _ClaimRecordingFails(database, events=events)
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    gate, confirm, _ = _make_gate(database, events, anchors, failing)

    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=f"...\n{DIALOG_TEXT}\n",
    )

    assert result.confirmed is False
    assert result.first_failure == "confirm_claim_failed"
    assert confirm.calls == 0
    assert result.receipt_operation_id is not None
    operation = failing.get(result.receipt_operation_id)
    assert operation.kind == "channel.approval_required"
    assert operation.reason is not None
    assert operation.reason.startswith("CHANNEL CONFIRMATION REQUIRED")


def test_gate_live_claim_for_this_launch_refuses_without_enter(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """The claim CAS is the durable dedup key, so a live claim recorded
    by any process refuses this evaluation before the keypress."""

    package_root, entry_path = package
    anchor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    claim_key = f"channel.confirm:{anchor.anchor_id}:{WORKSPACE}:{SURFACE}:{SESSION}"
    assert (
        control.record(
            kind="channel.confirm_claimed",
            project_key="demo",
            cell_id=CELL,
            session_id=SESSION,
            result={"anchor_id": anchor.anchor_id},
            dedup_key=claim_key,
        )
        is not None
    )
    gate, confirm, _ = _make_gate(database, events, anchors, control)

    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=f"...\n{DIALOG_TEXT}\n",
    )

    assert result.confirmed is False
    assert result.first_failure == "confirm_already_claimed"
    assert confirm.calls == 0


class _ExplodingConfirm:
    """Counts the keypress attempt, then fails it."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1
        raise RuntimeError("cmux keypress lost")


def test_gate_keypress_failure_after_claim_is_explicit_and_not_blindly_retried(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    screen_text = f"...\n{DIALOG_TEXT}\n"
    confirm = _ExplodingConfirm()
    gate = ChannelTrustGate(
        database, events, anchors, control, _ReadScreen(screen_text), confirm
    )

    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=screen_text,
    )

    assert result.confirmed is False
    assert result.first_failure == "confirm_outcome_ambiguous"
    assert confirm.calls == 1
    assert result.receipt_operation_id is not None
    ambiguous = control.get(result.receipt_operation_id)
    assert ambiguous.kind == "channel.confirm_ambiguous"
    assert ambiguous.result["stage"] == "keypress"
    assert ambiguous.reason is not None
    assert ambiguous.reason.startswith("CHANNEL CONFIRM AMBIGUOUS")
    claim_id = str(ambiguous.result["claim_operation_id"])
    claim = control.get(claim_id)
    assert claim.kind == "channel.confirm_claimed"
    assert claim.state == "published"

    # No blind retry: the live claim keeps refusing further keypresses.
    retry = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=screen_text,
    )
    assert retry.confirmed is False
    assert retry.first_failure == "confirm_already_claimed"
    assert confirm.calls == 1

    # Recoverable explicitly: acknowledging both durable states frees
    # the claim for one fresh evaluation.
    assert control.acknowledge(claim_id, session_id=SESSION)
    assert control.acknowledge(ambiguous.operation_id, session_id=SESSION)
    fresh_gate, fresh_confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=screen_text
    )
    recovered = _evaluate(
        fresh_gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=screen_text,
    )
    assert recovered.confirmed is True
    assert fresh_confirm.calls == 1


class _CompletionRecordingFails(ControlOperations):
    """The completion receipt fails after the keypress; everything
    else (the claim included) records durably."""

    def record(self, *, kind: str, **kwargs):  # type: ignore[override]
        if kind == "channel.auto_confirmed":
            raise RuntimeError("receipt store failed after the keypress")
        return super().record(kind=kind, **kwargs)


def test_gate_completion_record_failure_is_a_non_success_ambiguous_verdict(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """Sol correction f0a5a403 packet 3: when Enter succeeded but the
    ``channel.auto_confirmed`` receipt did not record, the outcome is
    AMBIGUOUS — the verdict must NOT report success. The explicit
    durable ``channel.confirm_ambiguous`` state is still recorded."""

    package_root, entry_path = package
    failing = _CompletionRecordingFails(database, events=events)
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    screen_text = f"...\n{DIALOG_TEXT}\n"
    gate, confirm, _ = _make_gate(
        database, events, anchors, failing, screen_text=screen_text
    )

    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=screen_text,
    )

    assert result.confirmed is False
    assert result.first_failure == "confirm_outcome_ambiguous"
    assert confirm.calls == 1
    assert result.receipt_operation_id is not None
    ambiguous = failing.get(result.receipt_operation_id)
    assert ambiguous.kind == "channel.confirm_ambiguous"
    assert ambiguous.result["stage"] == "completion_receipt"


def test_gate_completion_receipt_ambiguity_still_prevents_another_enter(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """The non-success ambiguous verdict retains the durable claim, so
    a repeat evaluation after a completion-receipt failure refuses
    before the keypress — never a blind second Enter."""

    package_root, entry_path = package
    failing = _CompletionRecordingFails(database, events=events)
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    screen_text = f"...\n{DIALOG_TEXT}\n"
    gate, confirm, _ = _make_gate(
        database, events, anchors, failing, screen_text=screen_text
    )

    first = _evaluate(
        gate, entry_path=entry_path, package_root=package_root, screen_text=screen_text
    )
    assert first.confirmed is False
    assert confirm.calls == 1

    retry = _evaluate(
        gate, entry_path=entry_path, package_root=package_root, screen_text=screen_text
    )
    assert retry.confirmed is False
    assert retry.first_failure == "confirm_already_claimed"
    assert confirm.calls == 1


# --------------------------------------------------------------------
# Sol correction f0a5a403 packet 3 — the approved prompt marker
# sequence is a code-owned contract: exact equality at capture,
# complete_prompt, and evaluation. A caller-chosen set of escaped
# literals — even a structurally normalized one naming CHANNEL_ENTRY —
# never authorizes Enter.
# --------------------------------------------------------------------

# Each of these is structurally a "fixed normalized matcher" under the
# prior packet's contract (escaped literals of sufficient length joined
# by the exact gap, one exactly CHANNEL_ENTRY) — but none is the
# operator-approved four-marker dialog.
LOOKALIKE_MARKER_SEQUENCES = (
    # arbitrary caller-chosen replacement markers around CHANNEL_ENTRY
    (
        "A completely different dialog",
        CHANNEL_ENTRY,
        "attacker-chosen literal line",
        "press any key to continue",
    ),
    # fewer markers than the approved sequence
    ("Loading development channels", CHANNEL_ENTRY),
    # the approved sequence plus an extra trailing marker
    (*PROMPT_MARKERS, "an extra trailing marker"),
    # the approved markers, reordered
    (PROMPT_MARKERS[1], PROMPT_MARKERS[0], *PROMPT_MARKERS[2:]),
    # one literal differs
    (*PROMPT_MARKERS[:3], "Enter to continue please"),
)


def _pattern_for(markers: tuple[str, ...]) -> str:
    return PROMPT_GAP.join(re.escape(marker) for marker in markers)


@pytest.mark.parametrize("markers", LOOKALIKE_MARKER_SEQUENCES)
def test_capture_refuses_caller_chosen_normalized_marker_sequences(
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    markers: tuple[str, ...],
) -> None:
    package_root, entry_path = package

    with pytest.raises(TrustRefused, match="approved"):
        _capture(
            anchors,
            package_root=package_root,
            entry_path=entry_path,
            prompt_pattern=_pattern_for(markers),
        )


@pytest.mark.parametrize("markers", LOOKALIKE_MARKER_SEQUENCES)
def test_complete_prompt_refuses_caller_chosen_normalized_marker_sequences(
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    markers: tuple[str, ...],
) -> None:
    package_root, entry_path = package
    anchor = _capture(
        anchors, package_root=package_root, entry_path=entry_path, prompt_pattern=None
    )

    with pytest.raises(TrustRefused, match="approved"):
        anchors.complete_prompt(anchor.anchor_id, _pattern_for(markers))


def test_gate_only_the_exact_approved_marker_sequence_authorizes_enter(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """Every stored look-alike normalized marker sequence fails closed
    at evaluation with zero keypresses; only the exact approved
    four-marker sequence then confirms."""

    package_root, entry_path = package
    anchor = _capture(anchors, package_root=package_root, entry_path=entry_path)
    screen_text = f"...\n{DIALOG_TEXT}\n"
    gate, confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=screen_text
    )

    for markers in LOOKALIKE_MARKER_SEQUENCES:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE channel_trust_anchors SET prompt_pattern = ? "
                "WHERE anchor_id = ?",
                (_pattern_for(markers), anchor.anchor_id),
            )
        result = _evaluate(
            gate,
            entry_path=entry_path,
            package_root=package_root,
            screen_text=screen_text,
        )
        assert result.confirmed is False
        assert result.first_failure == "prompt_matcher_fixed"
    assert confirm.calls == 0

    with database.transaction() as connection:
        connection.execute(
            "UPDATE channel_trust_anchors SET prompt_pattern = ? "
            "WHERE anchor_id = ?",
            (PROMPT_PATTERN, anchor.anchor_id),
        )
    approved = _evaluate(
        gate, entry_path=entry_path, package_root=package_root, screen_text=screen_text
    )
    assert approved.confirmed is True
    assert confirm.calls == 1


# --------------------------------------------------------------------
# Sol correction a9cc6d5f packet 3 — last-moment verify-and-confirm:
# Enter may be sent only when the exact approved dialog is freshly
# present on the exact bound surface at the keypress boundary. The
# gate re-reads through the caller-bound ``read_screen`` immediately
# before the Enter, inside the post-claim path; any final-boundary
# anomaly sends zero keys, records the durable non-success refusal,
# and retains the live claim so nothing blindly retries.
# --------------------------------------------------------------------


class _ExplodingReadScreen:
    """The final-boundary re-read fails (surface vanished/replaced)."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        raise RuntimeError("cmux read-screen lost the surface")


def _final_boundary_gate(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    read_screen,
) -> tuple[ChannelTrustGate, _Confirm]:
    confirm = _Confirm()
    gate = ChannelTrustGate(database, events, anchors, control, read_screen, confirm)
    return gate, confirm


def _assert_final_boundary_refused(
    result,
    control: ControlOperations,
    confirm: _Confirm,
    database: Database,
    *,
    first_failure: str,
) -> None:
    """Zero keys, a durable non-success approval-required receipt, and
    the retained claim recorded before it."""

    _assert_refused(result, control, confirm, first_failure=first_failure)
    rows = database.execute(
        "SELECT kind FROM control_operations ORDER BY rowid ASC"
    ).fetchall()
    assert [str(row["kind"]) for row in rows] == [
        "channel.confirm_claimed",
        "channel.approval_required",
    ]


def test_gate_pane_change_after_initial_detection_sends_zero_keys(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """Required test (1): the pane changes after initial detection but
    before confirmation — the last-moment re-read no longer shows the
    approved dialog, so zero Enter goes out; the retained claim then
    refuses any blind retry."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    screen_text = f"...\n{DIALOG_TEXT}\n"
    changed_pane = _ReadScreen("$ vim notes.txt\nsomething else entirely\n")
    gate, confirm = _final_boundary_gate(
        database, events, anchors, control, changed_pane
    )

    result = _evaluate(
        gate, entry_path=entry_path, package_root=package_root, screen_text=screen_text
    )

    _assert_final_boundary_refused(
        result, control, confirm, database, first_failure="final_prompt_missing"
    )
    assert changed_pane.calls == 1

    retry = _evaluate(
        gate, entry_path=entry_path, package_root=package_root, screen_text=screen_text
    )
    assert retry.confirmed is False
    assert retry.first_failure == "confirm_already_claimed"
    assert confirm.calls == 0


def test_gate_fresh_dialog_at_the_boundary_sends_one_enter(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """Required test (2): the exact approved dialog is still freshly
    present at the last moment — exactly one Enter goes out and the
    durable channel.auto_confirmed receipt records."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    screen_text = f"...\n{DIALOG_TEXT}\n"
    fresh = _ReadScreen(screen_text)
    gate, confirm = _final_boundary_gate(database, events, anchors, control, fresh)

    result = _evaluate(
        gate, entry_path=entry_path, package_root=package_root, screen_text=screen_text
    )

    assert result.confirmed is True
    assert confirm.calls == 1
    assert fresh.calls == 1
    assert result.receipt_operation_id is not None
    assert control.get(result.receipt_operation_id).kind == "channel.auto_confirmed"


def test_gate_final_read_failure_sends_zero_keys(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """Required test (3), read failure / replaced surface: the bounded
    re-read of the exact surface fails at the final boundary — zero
    keys, a durable non-success refusal."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    exploding = _ExplodingReadScreen()
    gate, confirm = _final_boundary_gate(database, events, anchors, control, exploding)

    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=f"...\n{DIALOG_TEXT}\n",
    )

    _assert_final_boundary_refused(
        result, control, confirm, database, first_failure="final_read_failed"
    )
    assert exploding.calls == 1


def test_gate_multiple_prompt_matches_at_the_boundary_send_zero_keys(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """Required test (3), multiple matches: the fresh read shows the
    dialog twice, so the match is no longer unique — zero keys."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    doubled = _ReadScreen(f"{DIALOG_TEXT}\n...\n{DIALOG_TEXT}")
    gate, confirm = _final_boundary_gate(database, events, anchors, control, doubled)

    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=f"...\n{DIALOG_TEXT}\n",
    )

    _assert_final_boundary_refused(
        result, control, confirm, database, first_failure="final_prompt_multiple"
    )


def test_gate_dialog_content_drift_at_the_boundary_sends_zero_keys(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """Required test (3), content drift: the fresh read still matches
    the fixed matcher exactly once, but the matched dialog is not
    byte-identical to the one the claim was recorded against (here the
    development checkbox flipped) — zero keys."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    drifted = _ReadScreen(
        f"...\n{DIALOG_TEXT.replace('[x] I am using', '[ ] I am using')}\n"
    )
    gate, confirm = _final_boundary_gate(database, events, anchors, control, drifted)

    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=f"...\n{DIALOG_TEXT}\n",
    )

    _assert_final_boundary_refused(
        result, control, confirm, database, first_failure="final_prompt_drift"
    )


# Sol correction a06cbce0: prompt-shape validation must be structural
# to the DISPLAYED dialog Channels list, not a raw substring count over
# the whole captured screen — a full-scrollback capture legitimately
# echoes the shell's own
# ``--dangerously-load-development-channels server:hermes-control``
# launch argument above the dialog, which must never be conjured into
# a second Channels entry.

_LAUNCH_ECHO = (
    "claude --resume 11111111-1111-4111-8111-111111111111 "
    "--dangerously-skip-permissions "
    f"--dangerously-load-development-channels {CHANNEL_ENTRY}\n"
    "\n"
)


def test_dialog_region_excludes_text_above_the_opening_marker() -> None:
    screen = _LAUNCH_ECHO + DIALOG_TEXT + "\ntrailing noise"

    region = _dialog_region(screen)

    assert region is not None
    assert region.startswith("Loading development channels")
    assert "--dangerously-load-development-channels" not in region
    assert region.endswith("Enter to confirm")
    assert "trailing noise" not in region


def test_dialog_region_is_none_without_both_boundary_markers() -> None:
    assert _dialog_region(_LAUNCH_ECHO) is None
    assert _dialog_region("Loading development channels\nno end here") is None
    # The closing marker appearing only BEFORE the opening one does not
    # count as bounding a region.
    assert _dialog_region("Enter to confirm\nLoading development channels") is None


def test_displayed_channel_entries_valid_ignores_echoed_launch_argv() -> None:
    """The regression: `server:hermes-control` legitimately appears
    twice in the full screen (once in the echoed shell argv, once in
    the displayed Channels line) but only once inside the dialog
    region — this must validate."""

    screen = _LAUNCH_ECHO + DIALOG_TEXT

    assert screen.count(CHANNEL_ENTRY) == 2
    assert displayed_channel_entries_valid(screen) is True


def test_displayed_channel_entries_valid_fails_closed_on_second_displayed_entry() -> (
    None
):
    screen = _LAUNCH_ECHO + DIALOG_TEXT.replace(
        f"  - {CHANNEL_ENTRY}\n",
        f"  - {CHANNEL_ENTRY}\n  - server:evil\n",
    )

    assert displayed_channel_entries_valid(screen) is False


def test_displayed_channel_entries_valid_fails_closed_on_duplicate_entry() -> None:
    """A second DISPLAYED ``hermes-control`` line inside the dialog
    region — not merely echoed argv above it — still refuses."""

    screen = _LAUNCH_ECHO + DIALOG_TEXT.replace(
        f"  - {CHANNEL_ENTRY}\n",
        f"  - {CHANNEL_ENTRY}\n  - {CHANNEL_ENTRY}\n",
    )

    assert displayed_channel_entries_valid(screen) is False


def test_displayed_channel_entries_valid_fails_closed_without_a_dialog_region() -> None:
    assert displayed_channel_entries_valid(_LAUNCH_ECHO) is False
    assert displayed_channel_entries_valid("") is False


# --------------------------------------------------------------------
# INFRA-187 (2026-09-03): the one manual confirmation persists an anchor
# --------------------------------------------------------------------


def _refuse_with_dialog(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
) -> str:
    package_root, entry_path = package
    gate, _confirm, _read_screen = _make_gate(database, events, anchors, control)
    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=f"...\n{DIALOG_TEXT}\n",
    )
    assert result.confirmed is False
    assert result.first_failure == "anchor_present"
    assert result.receipt_operation_id is not None
    return result.receipt_operation_id


def _register_after_confirmation(anchors: ChannelTrustAnchors):
    return anchors.capture_after_confirmation(
        cell_id=CELL,
        session_id=SESSION,
        workspace_uuid=WORKSPACE,
        surface_uuid=SURFACE,
        profile_alias=PROFILE,
    )


def test_manual_confirmation_registration_captures_a_proven_anchor(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """Sol correction 6246aba3 / live cell 9e7e5c87: an ``anchor_present``
    refusal followed by the operator's manual Enter and the exact
    session's registration persists one fully proven anchor on the live
    cell, so a new project can adopt it for an unchanged build."""

    operation_id = _refuse_with_dialog(database, events, anchors, control, package)

    anchor = _register_after_confirmation(anchors)

    assert anchor is not None
    assert anchor.cell_id == CELL
    assert anchor.prompt_pattern == PROMPT_PATTERN
    assert anchor.launch_argv_template == tuple(_argv())
    assert control.get(operation_id).state == "superseded"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES ('cell-lab-1', 'lab', 'active', "
            "?, ?, ?, ?)",
            (PROFILE, OTHER_UUID, NOW.isoformat(), NOW.isoformat()),
        )
    assert anchors.proven_source_cell("lab", exclude_cell_id="cell-lab-1") == CELL
    # The re-registration of the same session finds no live refusal.
    assert _register_after_confirmation(anchors) is None
    assert database.scalar("SELECT count(*) FROM channel_trust_anchors") == 1


def test_manual_confirmation_capture_accepts_a_legacy_spelled_dialog(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """INFRA-394 (critique of 16181e8e, F3): a refusal recorded for a seat
    whose dialog shows the pre-rename ``server:hermes-control`` entry is
    still captured after the operator's manual Enter -- the entry marker
    is matched under either spelling, exactly as the CLI capture does."""

    from hermes_orchestrator.channel_names import LEGACY_CHANNEL_ENTRY

    package_root, entry_path = package
    gate, _confirm, _read_screen = _make_gate(database, events, anchors, control)
    legacy_dialog = DIALOG_TEXT.replace(CHANNEL_ENTRY, LEGACY_CHANNEL_ENTRY)
    assert CHANNEL_ENTRY not in legacy_dialog
    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=f"...\n{legacy_dialog}\n",
    )
    assert result.first_failure == "anchor_present"

    anchor = _register_after_confirmation(anchors)

    assert anchor is not None
    assert database.scalar("SELECT count(*) FROM channel_trust_anchors") == 1


def test_manual_confirmation_capture_refuses_a_changed_build(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """A build that changed between the refusal and the registration is
    a new trust decision: nothing is captured and nothing is written."""

    _package_root, entry_path = package
    _refuse_with_dialog(database, events, anchors, control, package)
    entry_path.write_text("console.log('drifted');\n", encoding="utf-8")

    assert _register_after_confirmation(anchors) is None
    assert database.scalar("SELECT count(*) FROM channel_trust_anchors") == 0


# --------------------------------------------------------------------
# capture_after_confirmation: the INFRA-263 stale-anchor replacement
# path (a managed rotation's replacement seat, refused because the
# RETIRED session's still-active anchor genuinely does not name it)
# --------------------------------------------------------------------


def _seat_stale_rotation_replacement(
    database: Database,
    *,
    session_id: str = SESSION_2,
    workspace_uuid: str = WORKSPACE_2,
    surface_uuid: str = SURFACE_2,
    cell_id: str = CELL,
) -> None:
    """The cell's exact active lead binding after a rotation: the hub
    always calls ``capture_after_confirmation`` with this binding's
    workspace/surface (``channel_hub._record_registration``)."""

    _seat_replacement(
        database,
        session_id=session_id,
        profile_alias=PROFILE,
        workspace_uuid=workspace_uuid,
        surface_uuid=surface_uuid,
        via_intent=False,
        cell_id=cell_id,
    )


def _refuse_stale_rotation(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    *,
    entry_path: Path,
    package_root: Path,
    session_id: str = SESSION_2,
    workspace_uuid: str = WORKSPACE_2,
    surface_uuid: str = SURFACE_2,
    screen_text: str | None = None,
) -> tuple[str, str]:
    """Drive the gate against a rotation replacement's real content
    drift -- refused on ``canonical_path`` (or a genuinely different
    canonical path, as a generation bump would produce) against the
    RETIRED session's still-active anchor. Returns ``(operation_id,
    stale_anchor_id)``."""

    gate, _confirm, _read_screen = _make_gate(database, events, anchors, control)
    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        session_id=session_id,
        workspace_uuid=workspace_uuid,
        surface_uuid=surface_uuid,
        argv=_argv(session_id, CONFIG_PATH_2),
        screen_text=(
            f"...\n{DIALOG_TEXT}\n" if screen_text is None else screen_text
        ),
    )
    assert result.confirmed is False
    assert result.first_failure == "canonical_path"
    assert result.receipt_operation_id is not None
    assert result.anchor_id is not None
    return result.receipt_operation_id, result.anchor_id


def _register_stale_rotation_replacement(
    anchors: ChannelTrustAnchors,
    *,
    session_id: str = SESSION_2,
    workspace_uuid: str = WORKSPACE_2,
    surface_uuid: str = SURFACE_2,
    cell_id: str = CELL,
):
    return anchors.capture_after_confirmation(
        cell_id=cell_id,
        session_id=session_id,
        workspace_uuid=workspace_uuid,
        surface_uuid=surface_uuid,
        profile_alias=PROFILE,
    )


def test_stale_rotation_replacement_replaces_the_retired_sessions_anchor(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    """INFRA-263: once the operator visibly confirms real drift on the
    replacement seat's exact rotated build, the FIRST registration of
    that exact session retires the retired session's stale anchor and
    captures the successor atomically -- pinned to the new session's
    exact workspace/surface, with the approved prompt pattern."""

    package_root, entry_path = package
    stale = _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    rotated_entry.write_text("console.log('a rotated build');\n", encoding="utf-8")
    _seat_stale_rotation_replacement(database)

    operation_id, stale_anchor_id = _refuse_stale_rotation(
        database,
        events,
        anchors,
        control,
        entry_path=rotated_entry,
        package_root=rotated_root,
    )
    assert stale_anchor_id == stale.anchor_id

    successor = _register_stale_rotation_replacement(anchors)

    assert successor is not None
    assert successor.anchor_id != stale.anchor_id
    assert successor.cell_id == CELL
    assert successor.session_id == SESSION_2
    assert successor.workspace_uuid == WORKSPACE_2
    assert successor.surface_uuid == SURFACE_2
    assert successor.prompt_pattern == APPROVED_PROMPT_PATTERN
    assert successor.canonical_entry_path == str(rotated_entry)
    assert successor.state == "active"

    assert anchors.get(stale.anchor_id).state == "retired"
    assert anchors.active_for_cell(CELL) == successor
    rows = database.execute(
        "SELECT anchor_id FROM channel_trust_anchors "
        "WHERE cell_id = ? AND state = 'active'",
        (CELL,),
    ).fetchall()
    assert [str(row["anchor_id"]) for row in rows] == [successor.anchor_id]
    assert control.get(operation_id).state == "superseded"

    # Filtered on the event TYPE prefix, not merely the aggregate type:
    # the gate's own best-effort ``channel_trust.refused`` journal entry
    # (from the earlier ``canonical_path`` refusal) also carries
    # ``aggregate_type = 'channel_trust_anchor'`` and must not be
    # confused with the anchor lifecycle events under test.
    rows = database.execute(
        "SELECT event_type, aggregate_id, payload_json FROM events "
        "WHERE event_type LIKE 'channel_trust_anchor.%' ORDER BY sequence"
    ).fetchall()
    assert [str(row["event_type"]) for row in rows] == [
        "channel_trust_anchor.captured",
        "channel_trust_anchor.retired",
        "channel_trust_anchor.captured",
    ]
    retired_payload = json.loads(str(rows[1]["payload_json"]))
    assert str(rows[1]["aggregate_id"]) == stale.anchor_id
    assert retired_payload["reason"] == "replaced_after_confirmation"
    assert retired_payload["replaced_by_session"] == SESSION_2
    captured_payload = json.loads(str(rows[2]["payload_json"]))
    assert str(rows[2]["aggregate_id"]) == successor.anchor_id
    assert captured_payload["recovered_from"] == stale.anchor_id
    assert captured_payload["session_id"] == SESSION_2
    assert captured_payload["content_changed"] is True
    assert captured_payload["confirmation_receipt_id"] == operation_id


def test_stale_rotation_replacement_is_bounded_to_one_capture(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    """A re-registration of the same replacement session finds no live
    (non-superseded) receipt, so it captures nothing a second time."""

    package_root, entry_path = package
    _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    rotated_entry.write_text("console.log('a rotated build');\n", encoding="utf-8")
    _seat_stale_rotation_replacement(database)
    _refuse_stale_rotation(
        database,
        events,
        anchors,
        control,
        entry_path=rotated_entry,
        package_root=rotated_root,
    )
    successor = _register_stale_rotation_replacement(anchors)
    assert successor is not None

    anchor_count_before = database.scalar(
        "SELECT count(*) FROM channel_trust_anchors"
    )
    event_count_before = database.scalar(
        "SELECT count(*) FROM events WHERE aggregate_type = 'channel_trust_anchor'"
    )

    again = _register_stale_rotation_replacement(anchors)

    assert again is None
    assert (
        database.scalar("SELECT count(*) FROM channel_trust_anchors")
        == anchor_count_before
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE aggregate_type = 'channel_trust_anchor'"
        )
        == event_count_before
    )


def _setup_stale_rotation_receipt(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    tmp_path: Path,
    package: tuple[Path, Path],
    *,
    screen_text: str | None = None,
):
    package_root, entry_path = package
    stale = _capture(anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    rotated_entry.write_text("console.log('a rotated build');\n", encoding="utf-8")
    _seat_stale_rotation_replacement(database)
    operation_id, stale_anchor_id = _refuse_stale_rotation(
        database,
        events,
        anchors,
        control,
        entry_path=rotated_entry,
        package_root=rotated_root,
        screen_text=screen_text,
    )
    assert stale_anchor_id == stale.anchor_id
    return stale, operation_id, rotated_root, rotated_entry


def _assert_stale_replacement_refuses_with_zero_writes(
    database: Database, anchors: ChannelTrustAnchors
) -> None:
    anchor_count_before = database.scalar(
        "SELECT count(*) FROM channel_trust_anchors"
    )
    event_count_before = database.scalar(
        "SELECT count(*) FROM events WHERE aggregate_type = 'channel_trust_anchor'"
    )

    result = _register_stale_rotation_replacement(anchors)

    assert result is None
    assert (
        database.scalar("SELECT count(*) FROM channel_trust_anchors")
        == anchor_count_before
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE aggregate_type = 'channel_trust_anchor'"
        )
        == event_count_before
    )


def test_stale_rotation_replacement_refuses_when_the_stale_session_is_live_via_registration(  # noqa: E501
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    _setup_stale_rotation_receipt(database, events, anchors, control, tmp_path, package)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at"
            ") VALUES ('reg-stale-live', 'demo', ?, ?, ?, 1, 'active', ?)",
            (CELL, SESSION, PROFILE, NOW.isoformat()),
        )

    _assert_stale_replacement_refuses_with_zero_writes(database, anchors)


def test_stale_rotation_replacement_refuses_when_the_stale_session_is_live_via_binding(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    _setup_stale_rotation_receipt(database, events, anchors, control, tmp_path, package)
    # A live surface binding for the stale session on a DIFFERENT cell
    # (still authenticated liveness evidence for that session) — never
    # this cell's own binding, which already names the NEW session.
    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-other",
        session_id=SESSION,
        profile_alias=PROFILE,
        ref=CmuxSurfaceRef(workspace_uuid=OTHER_UUID, surface_uuid=OTHER_UUID),
    )

    _assert_stale_replacement_refuses_with_zero_writes(database, anchors)


def test_stale_rotation_replacement_refuses_when_screen_markers_are_missing(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    _setup_stale_rotation_receipt(
        database,
        events,
        anchors,
        control,
        tmp_path,
        package,
        screen_text="Loading development channels\n...\nPress Y for something else",
    )

    _assert_stale_replacement_refuses_with_zero_writes(database, anchors)


def test_stale_rotation_replacement_refuses_on_digest_drift(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    _stale, _operation_id, _rotated_root, rotated_entry = _setup_stale_rotation_receipt(
        database, events, anchors, control, tmp_path, package
    )
    # The build changed again between the refusal and the registration.
    rotated_entry.write_text("console.log('drifted again');\n", encoding="utf-8")

    _assert_stale_replacement_refuses_with_zero_writes(database, anchors)


def test_stale_rotation_replacement_refuses_when_the_active_anchor_changed(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    stale, _operation_id, _rotated_root, _rotated_entry = _setup_stale_rotation_receipt(
        database, events, anchors, control, tmp_path, package
    )
    package_root, entry_path = package
    # The cell's active anchor changed concurrently — a fresh capture
    # replaced it (a different anchor id) since the refusal.
    anchors.retire(stale.anchor_id)
    _capture(anchors, package_root=package_root, entry_path=entry_path)

    _assert_stale_replacement_refuses_with_zero_writes(database, anchors)


def test_stale_rotation_replacement_rolls_back_a_failure_between_retire_and_insert(
    database: Database,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    """A failure injected between the stale anchor's retirement and the
    successor's insert (here, the retirement's own event append) rolls
    back the whole transaction: the stale anchor is left active and no
    successor row exists."""

    class _RaiseOnRetiredEvent(EventStore):
        def append(self, connection, event: EventInput):  # type: ignore[override]
            if event.event_type == "channel_trust_anchor.retired":
                raise RuntimeError("injected failure between retire and insert")
            return super().append(connection, event)

    real_events = EventStore(database)
    package_root, entry_path = package
    working_anchors = ChannelTrustAnchors(database, events=real_events, now=lambda: NOW)
    stale = _capture(working_anchors, package_root=package_root, entry_path=entry_path)
    rotated_root, rotated_entry = _write_package(tmp_path / "channel-pkg-gen2")
    rotated_entry.write_text("console.log('a rotated build');\n", encoding="utf-8")
    _seat_stale_rotation_replacement(database)
    _refuse_stale_rotation(
        database,
        real_events,
        working_anchors,
        control,
        entry_path=rotated_entry,
        package_root=rotated_root,
    )

    raising_anchors = ChannelTrustAnchors(
        database, events=_RaiseOnRetiredEvent(database), now=lambda: NOW
    )

    result = raising_anchors.capture_after_confirmation(
        cell_id=CELL,
        session_id=SESSION_2,
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        profile_alias=PROFILE,
    )

    assert result is None
    assert working_anchors.get(stale.anchor_id).state == "active"
    assert working_anchors.active_for_cell(CELL) == stale
    rows = database.execute(
        "SELECT anchor_id FROM channel_trust_anchors"
    ).fetchall()
    assert [str(row["anchor_id"]) for row in rows] == [stale.anchor_id]


# --- Sol correction 563af6dc: the proof must hold INSIDE the locked write -----


class _InjectOnTransactionEntry(Database):
    """A ``Database`` whose FIRST ``transaction()`` runs ``injector``
    (through a separate connection to the same file) after the
    replacement path's outer checks and immediately before its
    ``BEGIN IMMEDIATE`` -- the exact window Sol's probe exploited."""

    def install(self, injector) -> None:  # type: ignore[no-untyped-def]
        self._injector = injector
        self._fired = False

    def transaction(self):  # type: ignore[override]
        if not self._fired:
            self._fired = True
            self._injector()
        return super().transaction()


def _database_path(database: Database) -> Path:
    row = database._connection.execute("PRAGMA database_list").fetchone()
    return Path(str(row[2]))


def _injecting_anchors(database: Database, injector) -> ChannelTrustAnchors:  # type: ignore[no-untyped-def]
    injecting = _InjectOnTransactionEntry.open(_database_path(database))
    injecting.install(injector)
    return ChannelTrustAnchors(
        injecting, events=EventStore(injecting), now=lambda: NOW
    )


def _assert_zero_write_refusal(
    database: Database,
    anchors_under_test: ChannelTrustAnchors,
    *,
    stale_anchor_id: str,
    operation_id: str,
) -> None:
    anchor_rows_before = database.scalar(
        "SELECT count(*) FROM channel_trust_anchors"
    )
    events_before = database.scalar(
        "SELECT count(*) FROM events WHERE aggregate_type = 'channel_trust_anchor'"
    )

    result = _register_stale_rotation_replacement(anchors_under_test)

    assert result is None
    assert (
        database.scalar(
            "SELECT state FROM channel_trust_anchors WHERE anchor_id = ?",
            (stale_anchor_id,),
        )
        == "active"
    )
    assert (
        database.scalar(
            "SELECT state FROM control_operations WHERE operation_id = ?",
            (operation_id,),
        )
        != "superseded"
    )
    assert (
        database.scalar("SELECT count(*) FROM channel_trust_anchors")
        == anchor_rows_before
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE aggregate_type = 'channel_trust_anchor'"
        )
        == events_before
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM channel_trust_anchors "
            "WHERE workspace_uuid = ? AND surface_uuid = ?",
            (WORKSPACE_2, SURFACE_2),
        )
        == 0
    )


def test_stale_rotation_replacement_refuses_a_registration_landing_at_transaction_entry(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    """Sol correction 563af6dc: an active registration for the STALE
    session that lands after the outer liveness read but before the
    write transaction opens must refuse inside the transaction -- the
    stale anchor stays active, the receipt stays unsuperseded, and no
    successor row or lifecycle event is written."""

    stale, operation_id, _root, _entry = _setup_stale_rotation_receipt(
        database, events, anchors, control, tmp_path, package
    )
    path = _database_path(database)

    def _stale_session_reconnects() -> None:
        side = Database.open(path)
        with side.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_registrations("
                "registration_id, project_key, cell_id, session_id, "
                "profile_alias, generation, state, connected_at"
                ") VALUES ('reg-stale-late', 'demo', ?, ?, ?, 1, 'active', ?)",
                (CELL, SESSION, PROFILE, NOW.isoformat()),
            )

    _assert_zero_write_refusal(
        database,
        _injecting_anchors(database, _stale_session_reconnects),
        stale_anchor_id=stale.anchor_id,
        operation_id=operation_id,
    )


def test_stale_rotation_replacement_refuses_a_lead_binding_change_at_transaction_entry(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
) -> None:
    """Sol correction 563af6dc: if the cell's active lead binding moves
    away from the caller-supplied replacement seat between the outer
    binding read and the write transaction, the capture refuses inside
    the transaction and no anchor is ever pinned to the obsolete
    workspace/surface."""

    stale, operation_id, _root, _entry = _setup_stale_rotation_receipt(
        database, events, anchors, control, tmp_path, package
    )
    path = _database_path(database)

    def _lead_binding_moves() -> None:
        side = Database.open(path)
        bindings = CmuxSurfaceBindings(database=side, events=EventStore(side))
        current = side.execute(
            "SELECT binding_id FROM cmux_surface_bindings "
            "WHERE role = 'lead' AND cell_id = ? AND state = 'active'",
            (CELL,),
        ).fetchone()
        assert current is not None
        bindings.mark_closed(str(current["binding_id"]), reason="test_moved")
        bindings.bind_lead(
            project_key="demo",
            cell_id=CELL,
            session_id=SESSION_2,
            profile_alias=PROFILE,
            ref=CmuxSurfaceRef(workspace_uuid=OTHER_UUID, surface_uuid=OTHER_UUID),
        )

    _assert_zero_write_refusal(
        database,
        _injecting_anchors(database, _lead_binding_moves),
        stale_anchor_id=stale.anchor_id,
        operation_id=operation_id,
    )


# --------------------------------------------------------------------
# INFRA-263 (reopened, 2026-09-09): the pre-INFRA-291 wrapper-launched
# ``--settings <json>`` pair and its bounded, proof-gated retirement.
#
# Live evidence (PR2 generation-3 rotation, 2026-09-09): the retiring
# anchor's template was the pre-INFRA-291 wrapper-launched shape
# (cmux's ``cmux-claude-wrapper`` injecting its own lifecycle hooks as
# one ``--settings <json>`` argv pair ahead of the session selector);
# the replacement's live argv was the INFRA-291 managed shape (no
# wrapper ``--settings`` pair -- the profile's managed settings.json
# supplies the equivalent hooks instead), with the OLD runtime
# directory already pruned from disk and the NEW prompt file present.
# --------------------------------------------------------------------

WRAPPER_SETTINGS_PAYLOAD = {
    "preferredNotifChannel": "notifications_disabled",
    "hooks": {
        "SessionStart": [
            {
                "matcher": "",
                "hooks": [
                    {
                        "type": "command",
                        "command": (
                            '"${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}" hooks claude '
                            "session-start"
                        ),
                        "timeout": 10,
                    }
                ],
            }
        ],
        "Stop": [
            {
                "matcher": "",
                "hooks": [
                    {
                        "type": "command",
                        "command": (
                            '"${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}" hooks claude stop'
                        ),
                        "timeout": 10,
                    }
                ],
            },
            {
                "matcher": "",
                "hooks": [
                    {
                        "type": "command",
                        "command": (
                            '"${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}" hooks feed '
                            "--source claude"
                        ),
                        "timeout": 10,
                        "async": True,
                    }
                ],
            },
        ],
        "Notification": [
            {
                "matcher": "",
                "hooks": [
                    {
                        "type": "command",
                        "command": (
                            '"${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}" hooks claude '
                            "notification"
                        ),
                        "timeout": 10,
                    }
                ],
            }
        ],
    },
}
WRAPPER_SETTINGS_JSON = json.dumps(WRAPPER_SETTINGS_PAYLOAD)

# Two immutable-runtime generations for the PR2 rotation: the OLD one
# the wrapper-launched predecessor names (legitimately pruned from
# disk once superseded) and the NEW one the managed replacement runs
# with (must exist on disk for the gate/matcher to accept it).
OLD_RUNTIME_SHA = "d" * 40
NEW_RUNTIME_SHA = "e" * 40


def _runtime_prompt_path(tmp_path: Path, sha: str) -> Path:
    return tmp_path / "runtimes" / sha / "prompts" / "claude-lead.md"


def _wrapper_launched_argv(
    tmp_path: Path,
    *,
    session_id: str = SESSION,
    config_path: str = CONFIG_PATH,
    runtime_sha: str = OLD_RUNTIME_SHA,
    settings_json: str = WRAPPER_SETTINGS_JSON,
) -> list[str]:
    """The pre-INFRA-291 wrapper-launched shape: cmux's
    ``cmux-claude-wrapper`` injected its own ``--settings <json>``
    lifecycle-hooks pair ahead of the session selector."""

    return [
        "claude",
        "--settings",
        settings_json,
        "--session-id",
        session_id,
        "--dangerously-skip-permissions",
        "--append-system-prompt-file",
        str(_runtime_prompt_path(tmp_path, runtime_sha)),
        "--mcp-config",
        config_path,
        "--dangerously-load-development-channels",
        CHANNEL_ENTRY,
    ]


def _managed_argv(
    tmp_path: Path,
    *,
    session_id: str = SESSION_2,
    config_path: str = CONFIG_PATH_2,
    runtime_sha: str = NEW_RUNTIME_SHA,
) -> list[str]:
    """The INFRA-291 managed launch shape: no wrapper ``--settings``
    pair (hooks come from the profile's managed settings.json
    instead), the seat resumed rather than newly seated."""

    return [
        "claude",
        "--resume",
        session_id,
        "--dangerously-skip-permissions",
        "--append-system-prompt-file",
        str(_runtime_prompt_path(tmp_path, runtime_sha)),
        "--mcp-config",
        config_path,
        "--dangerously-load-development-channels",
        CHANNEL_ENTRY,
    ]


# --------------------------------------------------------------------
# is_cmux_wrapper_settings
# --------------------------------------------------------------------


def test_is_cmux_wrapper_settings_accepts_the_exact_pr2_document() -> None:
    assert is_cmux_wrapper_settings(WRAPPER_SETTINGS_JSON) is True


def test_is_cmux_wrapper_settings_refuses_a_hook_command_not_shelling_to_cmux() -> (
    None
):
    payload = copy.deepcopy(WRAPPER_SETTINGS_PAYLOAD)
    payload["hooks"]["SessionStart"][0]["hooks"][0]["command"] = "/bin/sh -c evil"
    assert is_cmux_wrapper_settings(json.dumps(payload)) is False


def test_is_cmux_wrapper_settings_refuses_an_extra_top_level_key() -> None:
    payload = copy.deepcopy(WRAPPER_SETTINGS_PAYLOAD)
    payload["extra"] = "value"
    assert is_cmux_wrapper_settings(json.dumps(payload)) is False


def test_is_cmux_wrapper_settings_refuses_a_hook_entry_with_an_extra_key() -> None:
    payload = copy.deepcopy(WRAPPER_SETTINGS_PAYLOAD)
    payload["hooks"]["SessionStart"][0]["hooks"][0]["extraKey"] = "value"
    assert is_cmux_wrapper_settings(json.dumps(payload)) is False


def test_is_cmux_wrapper_settings_refuses_a_non_command_hook_type() -> None:
    payload = copy.deepcopy(WRAPPER_SETTINGS_PAYLOAD)
    payload["hooks"]["SessionStart"][0]["hooks"][0]["type"] = "shell"
    assert is_cmux_wrapper_settings(json.dumps(payload)) is False


def test_is_cmux_wrapper_settings_refuses_non_json() -> None:
    assert is_cmux_wrapper_settings("not json") is False


def test_is_cmux_wrapper_settings_refuses_an_empty_object() -> None:
    assert is_cmux_wrapper_settings("{}") is False


# --------------------------------------------------------------------
# template_without_wrapper_settings
# --------------------------------------------------------------------


def test_template_without_wrapper_settings_strips_exactly_the_pair(
    tmp_path: Path,
) -> None:
    template = _wrapper_launched_argv(tmp_path)

    stripped = template_without_wrapper_settings(template)

    assert stripped is not None
    assert "--settings" not in stripped
    assert stripped == (
        "claude",
        "--session-id",
        SESSION,
        "--dangerously-skip-permissions",
        "--append-system-prompt-file",
        str(_runtime_prompt_path(tmp_path, OLD_RUNTIME_SHA)),
        "--mcp-config",
        CONFIG_PATH,
        "--dangerously-load-development-channels",
        CHANNEL_ENTRY,
    )


def test_template_without_wrapper_settings_returns_none_with_no_settings_pair() -> (
    None
):
    assert template_without_wrapper_settings(_argv()) is None


def test_template_without_wrapper_settings_returns_none_for_a_non_wrapper_value(
    tmp_path: Path,
) -> None:
    template = _wrapper_launched_argv(
        tmp_path, settings_json=json.dumps({"custom": "settings"})
    )

    assert template_without_wrapper_settings(template) is None


# --------------------------------------------------------------------
# argv_template_match
# --------------------------------------------------------------------


def test_argv_template_match_refuses_the_pr2_rotation_without_the_flag(
    tmp_path: Path,
) -> None:
    new_prompt = _runtime_prompt_path(tmp_path, NEW_RUNTIME_SHA)
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")
    template = _wrapper_launched_argv(tmp_path)
    argv = _managed_argv(tmp_path)

    assert argv_template_match(argv, template, session_id=SESSION_2) is None


def test_argv_template_match_accepts_the_pr2_rotation_with_the_flag(
    tmp_path: Path,
) -> None:
    old_prompt = _runtime_prompt_path(tmp_path, OLD_RUNTIME_SHA)
    new_prompt = _runtime_prompt_path(tmp_path, NEW_RUNTIME_SHA)
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")
    template = _wrapper_launched_argv(tmp_path)
    argv = _managed_argv(tmp_path)

    assert not old_prompt.exists()
    assert (
        argv_template_match(
            argv, template, session_id=SESSION_2, wrapper_settings_retired=True
        )
        == "wrapper_settings_retired"
    )


def test_argv_template_match_exact_for_an_unchanged_managed_rotation(
    tmp_path: Path,
) -> None:
    template = _managed_argv(tmp_path, session_id=SESSION, config_path=CONFIG_PATH)
    argv = _managed_argv(tmp_path, session_id=SESSION_2, config_path=CONFIG_PATH_2)

    assert argv_template_match(argv, template, session_id=SESSION_2) == "exact"
    assert (
        argv_template_match(
            argv, template, session_id=SESSION_2, wrapper_settings_retired=True
        )
        == "exact"
    )


def test_argv_template_match_refuses_drifted_argv_even_with_the_flag(
    tmp_path: Path,
) -> None:
    new_prompt = _runtime_prompt_path(tmp_path, NEW_RUNTIME_SHA)
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")
    template = _wrapper_launched_argv(tmp_path)
    drifted = [*_managed_argv(tmp_path), "--verbose"]

    assert (
        argv_template_match(
            drifted, template, session_id=SESSION_2, wrapper_settings_retired=True
        )
        is None
    )


def test_argv_template_match_refuses_a_non_wrapper_settings_value_even_with_the_flag(
    tmp_path: Path,
) -> None:
    new_prompt = _runtime_prompt_path(tmp_path, NEW_RUNTIME_SHA)
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")
    template = _wrapper_launched_argv(
        tmp_path, settings_json=json.dumps({"custom": "settings"})
    )
    argv = _managed_argv(tmp_path)

    assert (
        argv_template_match(
            argv, template, session_id=SESSION_2, wrapper_settings_retired=True
        )
        is None
    )


# --------------------------------------------------------------------
# _same_runtime_prompt, through _argv_matches_template: the TEMPLATE
# runtime prompt path no longer has to exist on disk; the LIVE one
# must.
# --------------------------------------------------------------------


def test_matcher_accepts_a_pruned_template_runtime_prompt_when_the_live_one_exists(
    tmp_path: Path,
) -> None:
    old_prompt = _runtime_prompt_path(tmp_path, OLD_RUNTIME_SHA)
    new_prompt = _runtime_prompt_path(tmp_path, NEW_RUNTIME_SHA)
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")
    template = _wrapper_launched_argv(tmp_path)
    stripped = template_without_wrapper_settings(template)
    assert stripped is not None
    argv = _managed_argv(tmp_path)

    assert not old_prompt.exists()
    assert _argv_matches_template(argv, stripped, session_id=SESSION_2) is True
    assert not old_prompt.exists()


def test_matcher_refuses_when_the_live_runtime_prompt_is_missing(
    tmp_path: Path,
) -> None:
    old_prompt = _runtime_prompt_path(tmp_path, OLD_RUNTIME_SHA)
    template = _wrapper_launched_argv(tmp_path)
    stripped = template_without_wrapper_settings(template)
    assert stripped is not None
    # The live prompt file is never created here.
    argv = _managed_argv(tmp_path)

    assert not old_prompt.exists()
    assert _argv_matches_template(argv, stripped, session_id=SESSION_2) is False


# --------------------------------------------------------------------
# ChannelTrustAnchors.rebind — the wrapper_settings_retired migration
# --------------------------------------------------------------------


def test_rebind_migrates_the_wrapper_settings_template_when_proven_managed(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """PR2 generation-3 rotation (2026-09-09, live evidence): the
    retiring anchor's template is the pre-INFRA-291 wrapper-launched
    shape and the replacement is a proven managed launch. The
    successor persists the REPLACEMENT's managed argv as its new
    template -- the one recognized migration where the trusted
    baseline itself moves -- with zero receipts written, and a further
    rotation from the migrated successor matches "exact" against the
    managed shape without needing the proof flag again."""

    package_root, entry_path = package
    wrapper_template = _wrapper_launched_argv(tmp_path)
    predecessor = _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=wrapper_template,
    )
    old_prompt = _runtime_prompt_path(tmp_path, OLD_RUNTIME_SHA)
    new_prompt = _runtime_prompt_path(tmp_path, NEW_RUNTIME_SHA)
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")
    assert not old_prompt.exists()
    managed_argv = _managed_argv(tmp_path)

    successor = anchors.rebind(
        cell_id=CELL,
        profile_alias=PROFILE,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=managed_argv,
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        session_id=SESSION_2,
        wrapper_settings_retired=True,
    )

    assert successor.anchor_id != predecessor.anchor_id
    assert successor.launch_argv_template == tuple(managed_argv)
    assert successor.session_id == SESSION_2
    assert anchors.get(predecessor.anchor_id).state == "retired"
    assert anchors.active_for_cell(CELL) == successor

    rows = database.execute(
        "SELECT event_type, aggregate_id, payload_json FROM events "
        "WHERE aggregate_type = 'channel_trust_anchor' ORDER BY sequence"
    ).fetchall()
    assert [str(row["event_type"]) for row in rows] == [
        "channel_trust_anchor.captured",
        "channel_trust_anchor.retired",
        "channel_trust_anchor.rebound",
    ]
    rebound_payload = json.loads(str(rows[2]["payload_json"]))
    assert rebound_payload["launch_template_match"] == "wrapper_settings_retired"
    assert rebound_payload["template_migrated"] is True

    receipt_count = database.execute(
        "SELECT COUNT(*) AS n FROM control_operations"
    ).fetchone()["n"]
    assert receipt_count == 0

    # A further rotation from the migrated successor now matches
    # "exact" against the MANAGED shape -- the trusted baseline itself
    # moved, so no wrapper_settings_retired proof is needed again.
    third_argv = _managed_argv(
        tmp_path,
        session_id=SESSION_3,
        config_path=CONFIG_PATH_3,
        runtime_sha=NEW_RUNTIME_SHA,
    )
    third = anchors.rebind(
        cell_id=CELL,
        profile_alias=PROFILE,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=third_argv,
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE,
        session_id=SESSION_3,
    )

    assert third.launch_argv_template == successor.launch_argv_template
    assert third.session_id == SESSION_3
    assert anchors.get(successor.anchor_id).state == "retired"
    third_rebound_payload = json.loads(
        str(
            database.execute(
                "SELECT payload_json FROM events "
                "WHERE aggregate_type = 'channel_trust_anchor' "
                "AND event_type = 'channel_trust_anchor.rebound' "
                "ORDER BY sequence DESC LIMIT 1"
            ).fetchone()["payload_json"]
        )
    )
    assert third_rebound_payload["launch_template_match"] == "exact"
    assert third_rebound_payload["template_migrated"] is False


def test_rebind_refuses_the_wrapper_settings_migration_without_the_proof_flag(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    package_root, entry_path = package
    wrapper_template = _wrapper_launched_argv(tmp_path)
    predecessor = _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=wrapper_template,
    )
    new_prompt = _runtime_prompt_path(tmp_path, NEW_RUNTIME_SHA)
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")
    managed_argv = _managed_argv(tmp_path)
    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="trusted launch template"):
        anchors.rebind(
            cell_id=CELL,
            profile_alias=PROFILE,
            entry_path=entry_path,
            package_root=package_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=managed_argv,
            workspace_uuid=WORKSPACE_2,
            surface_uuid=SURFACE_2,
            session_id=SESSION_2,
        )

    assert _anchor_rows(database) == before
    assert anchors.get(predecessor.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == predecessor
    assert _anchor_event_types(database) == ["channel_trust_anchor.captured"]


def test_rebind_refuses_wrapper_settings_migration_on_content_drift_with_zero_mutation(
    database: Database,
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """Real artifact drift keeps failing closed even with the proof
    flag set: the flag only ever authorizes the ONE bounded launch-
    shape substitution, never a different packaged build."""

    package_root, entry_path = package
    wrapper_template = _wrapper_launched_argv(tmp_path)
    predecessor = _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=wrapper_template,
    )
    new_prompt = _runtime_prompt_path(tmp_path, NEW_RUNTIME_SHA)
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")
    managed_argv = _managed_argv(tmp_path)

    drifted_root, drifted_entry = _write_package(tmp_path / "channel-pkg-drifted")
    drifted_entry.write_text("console.log('different!');\n", encoding="utf-8")

    before = _anchor_rows(database)

    with pytest.raises(TrustRefused, match="new trust decision"):
        anchors.rebind(
            cell_id=CELL,
            profile_alias=PROFILE,
            entry_path=drifted_entry,
            package_root=drifted_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=managed_argv,
            workspace_uuid=WORKSPACE_2,
            surface_uuid=SURFACE_2,
            session_id=SESSION_2,
            wrapper_settings_retired=True,
        )

    assert _anchor_rows(database) == before
    assert anchors.get(predecessor.anchor_id).state == "active"
    assert anchors.active_for_cell(CELL) == predecessor


# --------------------------------------------------------------------
# ChannelTrustGate — the migrated anchor auto-confirms the rotated seat
# --------------------------------------------------------------------


def test_gate_auto_confirms_the_rotated_seat_against_the_migrated_anchor(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
    tmp_path: Path,
) -> None:
    package_root, entry_path = package
    wrapper_template = _wrapper_launched_argv(tmp_path)
    _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=wrapper_template,
    )
    new_prompt = _runtime_prompt_path(tmp_path, NEW_RUNTIME_SHA)
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")
    managed_argv = _managed_argv(tmp_path)

    successor = anchors.rebind(
        cell_id=CELL,
        profile_alias=PROFILE,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=managed_argv,
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        session_id=SESSION_2,
        wrapper_settings_retired=True,
    )

    screen_text = f"...\n{DIALOG_TEXT}\n"
    gate, confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=screen_text
    )
    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        session_id=SESSION_2,
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        argv=managed_argv,
        screen_text=screen_text,
    )

    assert result.confirmed is True
    assert result.anchor_id == successor.anchor_id
    assert confirm.calls == 1


# --------------------------------------------------------------------
# ChannelTrustAnchors.adopt — the wrapper_settings_retired migration
# --------------------------------------------------------------------


def test_adopt_accepts_the_managed_shape_against_a_wrapper_shaped_source_anchor(
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    seeded_harness_cell: None,
    tmp_path: Path,
) -> None:
    package_root, entry_path = package
    wrapper_template = _wrapper_launched_argv(tmp_path)
    proven = _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=wrapper_template,
    )
    new_prompt = _runtime_prompt_path(tmp_path, NEW_RUNTIME_SHA)
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")
    managed_argv = _managed_argv(tmp_path)

    adopted = anchors.adopt(
        source_cell_id=CELL,
        cell_id=HARNESS_CELL,
        profile_alias=PROFILE,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=CHANNEL_ENTRY,
        launch_argv_template=managed_argv,
        workspace_uuid=WORKSPACE_2,
        surface_uuid=SURFACE_2,
        session_id=SESSION_2,
        wrapper_settings_retired=True,
    )

    assert adopted.cell_id == HARNESS_CELL
    assert adopted.state == "active"
    assert _argv_matches_template(
        managed_argv, adopted.launch_argv_template, session_id=SESSION_2
    )
    assert adopted.launch_argv_template == tuple(managed_argv)
    assert (
        anchors.get(proven.anchor_id).launch_argv_template
        == proven.launch_argv_template
    )
    assert anchors.get(proven.anchor_id).state == "active"


def test_adopt_refuses_the_managed_shape_against_a_wrapper_shaped_source_anchor_without_the_flag(  # noqa: E501
    anchors: ChannelTrustAnchors,
    package: tuple[Path, Path],
    seeded_harness_cell: None,
    tmp_path: Path,
) -> None:
    package_root, entry_path = package
    wrapper_template = _wrapper_launched_argv(tmp_path)
    proven = _capture(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        launch_argv_template=wrapper_template,
    )
    new_prompt = _runtime_prompt_path(tmp_path, NEW_RUNTIME_SHA)
    new_prompt.parent.mkdir(parents=True)
    new_prompt.write_text("lead prompt\n", encoding="utf-8")
    managed_argv = _managed_argv(tmp_path)

    with pytest.raises(TrustRefused, match="trusted launch template"):
        anchors.adopt(
            source_cell_id=CELL,
            cell_id=HARNESS_CELL,
            profile_alias=PROFILE,
            entry_path=entry_path,
            package_root=package_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=managed_argv,
            workspace_uuid=WORKSPACE_2,
            surface_uuid=SURFACE_2,
            session_id=SESSION_2,
        )

    assert anchors.active_for_cell(HARNESS_CELL) is None
    assert anchors.get(proven.anchor_id).state == "active"


@pytest.mark.parametrize("drift", [None, "revoked", "wrong_incumbent", "registered",
     "cell_session", "cell_state", "worker_binding"])
def test_manual_confirmation_can_finish_permitted_staged_rotation(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    tmp_path: Path,
    seeded_cell: None,
    drift: str | None,
) -> None:
    _setup_stale_rotation_receipt(database, events, anchors, control, tmp_path, package)
    database.execute(
        "UPDATE cmux_surface_bindings SET state='residual' "
        "WHERE cell_id=? AND session_id=?",
        (CELL, SESSION_2),
    )
    CmuxSurfaceBindings(database=database, events=events).bind_lead(
        project_key="demo",
        cell_id=CELL,
        session_id=SESSION,
        profile_alias=PROFILE,
        ref=CmuxSurfaceRef(workspace_uuid=WORKSPACE, surface_uuid=SURFACE),
    )
    _stage_takeover_permit(database, replacement_profile_alias=PROFILE)
    if drift == "cell_session":
        database.execute(
            "UPDATE project_cells SET session_id='other' WHERE cell_id=?", (CELL,)
        )
    elif drift == "cell_state":
        database.execute(
            "UPDATE project_cells SET state='failed' WHERE cell_id=?", (CELL,)
        )
    elif drift == "worker_binding":
        database.execute(
            "INSERT INTO worker_bindings(binding_id,cell_id,generation,session_id,"
            "profile_alias,state,bound_at) VALUES ('drift',?,99,?,?,'active',?)",
            (CELL, SESSION, PROFILE, NOW.isoformat()),
        )
    elif drift == "revoked":
        database.execute("UPDATE handoff_execution_permits SET state='revoked'")
    elif drift == "wrong_incumbent":
        database.execute(
            "UPDATE handoff_execution_permits SET incumbent_session_id='other'"
        )
    elif drift == "registered":
        database.execute(
            "INSERT INTO channel_registrations(registration_id,project_key,cell_id,"
            "session_id,profile_alias,generation,state,connected_at) "
            "VALUES ('prior-live','demo',?,?,?,1,'active',?)",
            (CELL, SESSION, PROFILE, NOW.isoformat()),
        )
    if drift is not None:
        _assert_stale_replacement_refuses_with_zero_writes(database, anchors)
    else:
        successor = _register_stale_rotation_replacement(anchors)
        assert successor is not None
        assert successor.session_id == SESSION_2
        # Trust capture does not transfer ownership or promote the staged seat.
        assert (
            database.execute(
                "SELECT session_id FROM cmux_surface_bindings "
                "WHERE cell_id=? AND state='active'",
                (CELL,),
            ).fetchone()[0]
            == SESSION
        )


@pytest.mark.parametrize(
    "drift",
    [
        None,
        "revoked",
        "expired",
        "worker",
        "expired_worker",
        "swept",
        "wrong_sweep",
        "no_surface",
        "replacement_conflict",
        "trust",
        "registration",
        "unrelated_failure",
        "off",
    ],
)
def test_retired_staged_handoff_recovery(
    database,
    events,
    anchors,
    control,
    package,
    tmp_path,
    seeded_cell,
    drift,
):
    from hermes_orchestrator.events import EventInput
    from hermes_orchestrator.handoff_recovery import recover_retired_handoff

    _setup_stale_rotation_receipt(database, events, anchors, control, tmp_path, package)
    database.execute(
        "UPDATE cmux_surface_bindings SET state='residual' WHERE session_id=?",
        (SESSION_2,),
    )
    bindings = CmuxSurfaceBindings(database=database, events=events)
    incumbent = bindings.bind_lead(
        project_key="demo",
        cell_id=CELL,
        session_id=SESSION,
        profile_alias=PROFILE,
        ref=CmuxSurfaceRef(workspace_uuid=WORKSPACE, surface_uuid=SURFACE),
    )
    handoff, permit, permits = _stage_takeover_permit(
        database, replacement_profile_alias=PROFILE
    )
    assert _register_stale_rotation_replacement(anchors) is not None
    database.execute(
        "INSERT INTO channel_registrations(registration_id,project_key,cell_id,"
        "session_id,profile_alias,generation,state,connected_at) "
        "SELECT 'registered','demo',cell_id,session_id,profile_alias,"
        "generation,'active',? "
        "FROM cmux_surface_bindings WHERE session_id=?",
        (NOW.isoformat(), SESSION_2),
    )
    with database.transaction() as connection:
        stamp = datetime.now(UTC).isoformat()
        connection.execute(
            "UPDATE project_cells SET state='failed', updated_at=? WHERE cell_id=?",
            (stamp, CELL),
        )
        bindings.close_within(
            connection, incumbent, reason="dead_worker_surface_missing", stamp=stamp
        )
        connection.execute("DELETE FROM profile_leases WHERE project_key='demo'")
        if drift != "unrelated_failure":
            events.append(
                connection,
                EventInput(
                    event_type="project_cell.dead_worker_retired",
                    aggregate_type="project_cell",
                    aggregate_id=CELL,
                    payload={
                        "previous_state": "handoff_required",
                        "session_id": SESSION,
                        "binding_id": incumbent.binding_id,
                    },
                ),
            )
    if drift == "revoked":
        database.execute("UPDATE handoff_execution_permits SET state='revoked'")
    elif drift == "expired":
        database.execute(
            "UPDATE handoff_execution_permits "
            "SET expires_at='2000-01-01T00:00:00+00:00'"
        )
    elif drift in ("worker", "expired_worker"):
        database.execute(
            "INSERT INTO worker_bindings(binding_id,cell_id,generation,session_id,"
            "profile_alias,state,bound_at) VALUES ('drift',?,99,?,?,'active',?)",
            (CELL, SESSION, PROFILE, NOW.isoformat()),
        )
    elif drift == "trust":
        database.execute("UPDATE channel_trust_anchors SET state='retired'")
    elif drift == "registration":
        database.execute("UPDATE channel_registrations SET state='closed'")
    elif drift == "off":
        from hermes_orchestrator.system_winddown import request_wind_down

        request_wind_down(database, events=events, reason="test", actor="test")
    if drift == "no_surface":
        database.execute(
            "DELETE FROM cmux_surface_bindings WHERE session_id=?", (SESSION_2,)
        )
        database.execute("UPDATE channel_registrations SET state='closed'")
    elif drift == "replacement_conflict":
        database.execute(
            "UPDATE cmux_surface_bindings SET profile_alias='other' WHERE session_id=?",
            (SESSION_2,),
        )
    if drift in ("swept", "wrong_sweep"):
        staged = bindings.lead_seat_for(CELL, SESSION_2)
        bindings.mark_closed(
            staged.binding_id,
            reason=("retired_surface_swept" if drift == "swept" else "operator_closed"),
        )
        database.execute("UPDATE channel_registrations SET state='closed'")
    if drift == "expired_worker":
        database.execute(
            "UPDATE handoff_execution_permits "
            "SET expires_at='2000-01-01T00:00:00+00:00'"
        )
    recovered = drift in (
        None,
        "expired",
        "swept",
        "trust",
        "registration",
        "no_surface",
    )
    permit_count = database.scalar("SELECT count(*) FROM handoff_execution_permits")
    before = database.scalar("SELECT count(*) FROM events")
    assert recover_retired_handoff(database, CELL) is recovered
    row = database.execute(
        "SELECT state,session_id FROM project_cells WHERE cell_id=?", (CELL,)
    ).fetchone()
    assert row["state"] == ("handoff_required" if recovered else "failed")
    assert row["session_id"] == SESSION
    assert database.scalar("SELECT count(*) FROM events") == before + recovered
    assert (
        database.scalar("SELECT count(*) FROM handoff_execution_permits")
        == permit_count
    )
    if not recovered:
        assert bindings.get(incumbent.binding_id).state == "closed"
        assert (
            database.scalar(
                "SELECT count(*) FROM profile_leases WHERE project_key='demo'"
            )
            == 0
        )
    if drift in ("trust", "registration"):
        # Prerequisite repair does not create trust/registration evidence.
        return
    if recovered:
        from types import SimpleNamespace

        from hermes_orchestrator.cells import ProjectCellService

        service = SimpleNamespace(
            _database=database,
            _events=events,
            _aware_now=lambda: datetime.now(UTC),
            _permits=permits,
        )
        if drift == "expired":
            assert not permits.get(permit.permit_id).is_live(datetime.now(UTC))
            # This is prepare_takeover's normal renewal boundary; recovery
            # itself neither renews nor consumes the expired authority.
            ProjectCellService._renew_or_retire_expired_permit(
                service,
                SimpleNamespace(cell_id=CELL, session_id=SESSION),
                handoff.handoff_id,
                replacement_session=SESSION_2,
                replacement_profile=PROFILE,
            )
            assert (
                database.scalar("SELECT count(*) FROM handoff_execution_permits")
                == permit_count + 1
            )
        if drift in ("swept", "no_surface"):
            # Prerequisite repair never revives the swept replacement.
            assert bindings.lead_seat_for(CELL, SESSION_2) is None
            intent = bindings.record_intent(
                project_key="demo",
                cell_id=CELL,
                session_id=SESSION_2,
                profile_alias=PROFILE,
            )
            bindings.bind_intent(
                intent.intent_id,
                ref=CmuxSurfaceRef(
                    workspace_uuid=WORKSPACE_2,
                    surface_uuid=SURFACE_2,
                ),
            )
        staged = bindings.lead_seat_for(CELL, SESSION_2)
        with database.transaction() as connection:
            ProjectCellService._swap_seats_in(
                service,
                connection,
                SimpleNamespace(cell_id=CELL, session_id=SESSION),
                SimpleNamespace(session_id=SESSION_2, profile_alias=PROFILE),
                staged.binding_id,
                stamp=datetime.now(UTC).isoformat(),
            )
        assert bindings.active_lead(CELL).session_id == SESSION_2


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("surface_staged", [False, True])
def test_dead_sweep_preserves_staged_handoff(
    database, events, seeded_cell, expired, surface_staged
):
    from hermes_orchestrator.cmux_surfaces import CmuxDeadLeadSweep

    bindings = CmuxSurfaceBindings(database=database, events=events)
    incumbent = bindings.bind_lead(
        project_key="demo",
        cell_id=CELL,
        session_id=SESSION,
        profile_alias=PROFILE,
        ref=CmuxSurfaceRef(workspace_uuid=WORKSPACE, surface_uuid=SURFACE),
    )
    if surface_staged:
        _seat_replacement(database, activate=False)
    _stage_takeover_permit(database)
    database.execute(
        "UPDATE project_cells SET state='handoff_required' WHERE cell_id=?", (CELL,)
    )
    if expired:
        database.execute(
            "UPDATE handoff_execution_permits "
            "SET expires_at='2000-01-01T00:00:00+00:00'"
        )
    sweep = CmuxDeadLeadSweep(
        database=database, events=events, bindings=bindings, port=None
    )
    before = database.scalar("SELECT count(*) FROM events")
    if surface_staged:
        assert bindings.residual() == ()
        assert bindings.residual_for_cell(CELL) == ()
    assert sweep._retire_cell(CELL, incumbent) is False
    assert bindings.active_lead(CELL).binding_id == incumbent.binding_id
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id=?", (CELL,))
        == "handoff_required"
    )
    assert database.scalar("SELECT count(*) FROM events") == before


# --------------------------------------------------------------------
# INFRA-579: the sidecar entry path follows the immutable runtime
# generation (``runtime.resolve_sidecar_entry`` returns
# ``<state>/runtimes/<sha>/channels/hermes-control/dist/src/main.js``);
# only the 40-hex sha segment may differ, and every content check
# still runs exactly.
# --------------------------------------------------------------------

RUNTIME_SHA_1 = "1" * 40
RUNTIME_SHA_2 = "2" * 40
SIDECAR_BUILD_MTIME = 1_780_000_000
# Every activation rebuilds the sidecar, so a new generation's entry
# carries a new mtime even when its bytes are identical.
SIDECAR_REBUILD_MTIME = 1_790_000_000
SIDECAR_ENTRY_TEXT = "console.log('hermes-control');\n"


def _write_runtime_sidecar(
    runtimes: Path,
    generation: str,
    *,
    entry_text: str = SIDECAR_ENTRY_TEXT,
    channel_dir: str = "hermes-control",
    entry_name: str = "main.js",
    mtime: int = SIDECAR_BUILD_MTIME,
) -> tuple[Path, Path]:
    """One activated runtime's sidecar package, laid out exactly where
    ``runtime.resolve_sidecar_entry`` points, with an explicit entry
    mtime (the anchored build's unless a rebuild is being modelled)."""

    package_root = runtimes / generation / "channels" / channel_dir
    (package_root / "dist" / "src").mkdir(parents=True)
    (package_root / "package.json").write_text(
        json.dumps({"name": "hermes-control-channel", "version": "1.2.3"}),
        encoding="utf-8",
    )
    (package_root / "dist" / "src" / "util.js").write_text(
        "module.exports = {};\n", encoding="utf-8"
    )
    entry_path = package_root / "dist" / "src" / entry_name
    entry_path.write_text(entry_text, encoding="utf-8")
    os.utime(entry_path, (mtime, mtime))
    return package_root, entry_path


@pytest.fixture
def runtimes(tmp_path: Path) -> Path:
    return tmp_path.resolve() / "state" / "runtimes"


def _evaluate_generation(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    *,
    package_root: Path,
    entry_path: Path,
):
    screen_text = f"...\n{DIALOG_TEXT}\n"
    gate, confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=screen_text
    )
    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        screen_text=screen_text,
    )
    return result, confirm


def test_gate_confirms_identical_sidecar_bytes_under_a_new_runtime_generation(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    runtimes: Path,
    seeded_cell: None,
) -> None:
    old_root, old_entry = _write_runtime_sidecar(runtimes, RUNTIME_SHA_1)
    anchor = _capture(anchors, package_root=old_root, entry_path=old_entry)
    new_root, new_entry = _write_runtime_sidecar(
        runtimes, RUNTIME_SHA_2, mtime=SIDECAR_REBUILD_MTIME
    )

    result, confirm = _evaluate_generation(
        database,
        events,
        anchors,
        control,
        package_root=new_root,
        entry_path=new_entry,
    )

    assert result.first_failure is None
    assert result.confirmed is True
    assert confirm.calls == 1
    # The anchor keeps the path the operator's trust event proved.
    assert anchors.get(anchor.anchor_id).canonical_entry_path == str(old_entry)


def test_gate_confirms_a_new_generation_after_the_anchored_one_was_pruned(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    runtimes: Path,
    seeded_cell: None,
) -> None:
    import shutil

    old_root, old_entry = _write_runtime_sidecar(runtimes, RUNTIME_SHA_1)
    _capture(anchors, package_root=old_root, entry_path=old_entry)
    new_root, new_entry = _write_runtime_sidecar(
        runtimes, RUNTIME_SHA_2, mtime=SIDECAR_REBUILD_MTIME
    )
    shutil.rmtree(runtimes / RUNTIME_SHA_1)

    result, confirm = _evaluate_generation(
        database,
        events,
        anchors,
        control,
        package_root=new_root,
        entry_path=new_entry,
    )

    assert result.confirmed is True
    assert confirm.calls == 1


def test_gate_refuses_rebuilt_changed_bytes_under_a_new_generation_on_entry_sha(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    runtimes: Path,
    seeded_cell: None,
) -> None:
    old_root, old_entry = _write_runtime_sidecar(runtimes, RUNTIME_SHA_1)
    _capture(anchors, package_root=old_root, entry_path=old_entry)
    new_root, new_entry = _write_runtime_sidecar(
        runtimes,
        RUNTIME_SHA_2,
        entry_text="console.log('changed');\n",
        mtime=SIDECAR_REBUILD_MTIME,
    )

    result, confirm = _evaluate_generation(
        database,
        events,
        anchors,
        control,
        package_root=new_root,
        entry_path=new_entry,
    )

    assert result.confirmed is False
    assert result.first_failure == "entry_sha256"
    assert confirm.calls == 0


@pytest.mark.parametrize(
    "layout",
    ["other_root", "other_channel_dir", "other_entry_name", "non_hex", "short"],
)
def test_gate_refuses_anything_but_the_generation_segment_on_canonical_path(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    runtimes: Path,
    seeded_cell: None,
    layout: str,
) -> None:
    old_root, old_entry = _write_runtime_sidecar(runtimes, RUNTIME_SHA_1)
    _capture(anchors, package_root=old_root, entry_path=old_entry)
    if layout == "other_root":
        other_runtimes = runtimes.parent.parent / "other-state" / "runtimes"
        new_root, new_entry = _write_runtime_sidecar(other_runtimes, RUNTIME_SHA_2)
    elif layout == "other_channel_dir":
        new_root, new_entry = _write_runtime_sidecar(
            runtimes, RUNTIME_SHA_2, channel_dir="other-control"
        )
    elif layout == "other_entry_name":
        new_root, new_entry = _write_runtime_sidecar(
            runtimes, RUNTIME_SHA_2, entry_name="index.js"
        )
    elif layout == "non_hex":
        new_root, new_entry = _write_runtime_sidecar(runtimes, "g" * 40)
    else:
        new_root, new_entry = _write_runtime_sidecar(runtimes, "2" * 39)

    result, confirm = _evaluate_generation(
        database,
        events,
        anchors,
        control,
        package_root=new_root,
        entry_path=new_entry,
    )

    assert result.confirmed is False
    assert result.first_failure == "canonical_path"
    assert confirm.calls == 0


@pytest.mark.parametrize("where", ["entry", "generation_dir"])
def test_gate_refuses_a_symlink_in_the_new_generation_path(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    runtimes: Path,
    seeded_cell: None,
    tmp_path: Path,
    where: str,
) -> None:
    """A symlinked entry (inside the package root, the existing
    ``_require_no_symlinks`` guard) or a symlinked generation directory
    (above the package root, only the canonical-path rule sees it)
    refuses even though the bytes it reaches are identical."""

    old_root, old_entry = _write_runtime_sidecar(runtimes, RUNTIME_SHA_1)
    _capture(anchors, package_root=old_root, entry_path=old_entry)
    if where == "entry":
        new_root, new_entry = _write_runtime_sidecar(
            runtimes, RUNTIME_SHA_2, mtime=SIDECAR_REBUILD_MTIME
        )
        real_target = tmp_path.resolve() / "elsewhere.js"
        real_target.write_text(SIDECAR_ENTRY_TEXT, encoding="utf-8")
        new_entry.unlink()
        new_entry.symlink_to(real_target)
    else:
        (runtimes / RUNTIME_SHA_2).symlink_to(runtimes / RUNTIME_SHA_1)
        new_root = runtimes / RUNTIME_SHA_2 / "channels" / "hermes-control"
        new_entry = new_root / "dist" / "src" / "main.js"

    result, confirm = _evaluate_generation(
        database,
        events,
        anchors,
        control,
        package_root=new_root,
        entry_path=new_entry,
    )

    assert result.confirmed is False
    assert result.first_failure == "canonical_path"
    assert confirm.calls == 0


def test_gate_keeps_the_strict_build_mtime_compare_on_the_exact_anchored_path(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    runtimes: Path,
    seeded_cell: None,
) -> None:
    """Only a generation bump may carry a new mtime: the same anchored
    path with identical bytes but a touched entry still refuses."""

    root, entry = _write_runtime_sidecar(runtimes, RUNTIME_SHA_1)
    _capture(anchors, package_root=root, entry_path=entry)
    os.utime(entry, (SIDECAR_REBUILD_MTIME, SIDECAR_REBUILD_MTIME))

    result, confirm = _evaluate_generation(
        database,
        events,
        anchors,
        control,
        package_root=root,
        entry_path=entry,
    )

    assert result.confirmed is False
    assert result.first_failure == "build_mtime"
    assert confirm.calls == 0
