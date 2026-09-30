"""INFRA-394 stage 1: the control channel presents as ``harness-control``.

Every pre-rename spelling must resolve to the same operation and the
same durable identity:

* a trust anchor captured with ``server:hermes-control`` verifies a
  launch presenting ``server:harness-control``, and vice versa, through
  the ONE canonicalisation (``hermes_orchestrator.channel_names``) that
  capture and the gate both use;
* the at-most-once confirm claim is the same claim whichever spelling
  the launch presents, so the two spellings can never confirm twice;
* a rebind that only re-spells the channel still carries workspace
  authority (``seat_workspaces._equivalent_active_anchor``);
* the generated MCP config and its validators accept a config written
  before the rename;
* anything that is neither spelling still fails closed.

The sidecar's own bytes are deliberately unchanged (critique of
16181e8e, F5): its manifest name and advertised tool stay the legacy
ones, so every live anchor's digests still hold. That is asserted
here too.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from hermes_orchestrator.channel_names import (
    CHANNEL_ENTRY,
    CHANNEL_SERVER_NAME,
    CONTROL_ENV_PREFIX,
    LEGACY_CHANNEL_ENTRY,
    LEGACY_CHANNEL_SERVER_NAME,
    LEGACY_CONTROL_ENV_PREFIX,
    canonical_channel_entry,
    canonical_server_name,
    control_env,
    control_env_matches,
    control_env_names,
    read_control_env,
    sole_control_server,
)
from hermes_orchestrator.channel_trust import (
    APPROVED_PROMPT_PATTERN,
    ChannelTrustAnchors,
    TrustRefused,
    _argv_matches_template,
    compatible_prompt_matcher,
    displayed_channel_entries_valid,
    same_channel_entry,
)
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from tests import test_channel_trust as _trust
from tests.test_channel_trust import (
    CONFIG_PATH,
    PROFILE,
    PROMPT_GAP,
    SESSION,
    SURFACE,
    WORKSPACE,
    _argv,
    _evaluate,
    _make_gate,
)

# The trust fixtures are test_channel_trust's own; binding them here is
# what registers them for this module (pytest collects fixtures by
# module attribute).
anchors = _trust.anchors
control = _trust.control
database = _trust.database
events = _trust.events
package = _trust.package
seeded_cell = _trust.seeded_cell

CELL = "cell-trust-1"

_MARKERS_BEFORE = (
    "Loading development channels",
    LEGACY_CHANNEL_ENTRY,
    "I am using this for local development",
    "Enter to confirm",
)
#: Exactly the prompt pattern an anchor captured BEFORE INFRA-394 stored.
LEGACY_PROMPT_PATTERN = PROMPT_GAP.join(re.escape(m) for m in _MARKERS_BEFORE)


def _dialog(entry: str) -> str:
    return (
        "...\nLoading development channels\n"
        f"  - {entry}\n"
        "  [x] I am using this for local development\n"
        "  Press Enter to confirm, Esc to cancel\n"
    )


def _argv_with(entry: str) -> list[str]:
    argv = _argv()
    assert argv[-1] == CHANNEL_ENTRY
    argv[-1] = entry
    return argv


def _capture_with(
    anchors: ChannelTrustAnchors,
    *,
    package_root: Path,
    entry_path: Path,
    entry: str,
    prompt_pattern: str,
):
    return anchors.capture(
        cell_id=CELL,
        profile_alias=PROFILE,
        entry_path=entry_path,
        package_root=package_root,
        channel_entry=entry,
        launch_argv_template=_argv_with(entry),
        workspace_uuid=WORKSPACE,
        surface_uuid=SURFACE,
        session_id=SESSION,
        prompt_pattern=prompt_pattern,
    )


# --------------------------------------------------------------------
# The one canonicalisation
# --------------------------------------------------------------------


def test_the_canonical_names_are_the_harness_names() -> None:
    assert CHANNEL_SERVER_NAME == "harness-control"
    assert CHANNEL_ENTRY == "server:harness-control"
    assert LEGACY_CHANNEL_SERVER_NAME == "hermes-control"
    assert LEGACY_CHANNEL_ENTRY == "server:hermes-control"


@pytest.mark.parametrize(
    ("function", "new", "old"),
    [
        (canonical_channel_entry, CHANNEL_ENTRY, LEGACY_CHANNEL_ENTRY),
        (canonical_server_name, CHANNEL_SERVER_NAME, LEGACY_CHANNEL_SERVER_NAME),
    ],
)
def test_both_spellings_canonicalise_to_the_new_one_and_nothing_else_does(
    function, new: str, old: str
) -> None:
    assert function(new) == new
    assert function(old) == new
    for other in ("", "server:other", "harness", new.upper(), f"{new} ", None, 3):
        assert function(other) is None


def test_the_sidecar_bytes_keep_the_legacy_names() -> None:
    """F5: the sidecar's manifest name and advertised tool are inside the
    digested package root live anchors hold, so they stay the legacy
    spellings until the next sidecar change that forces re-trust."""

    root = Path(__file__).resolve().parents[1] / "channels" / "hermes-control"
    manifest = json.loads((root / "package.json").read_text(encoding="utf-8"))
    assert manifest["name"] == LEGACY_CHANNEL_SERVER_NAME
    mcp = (root / "src" / "mcp.ts").read_text(encoding="utf-8")
    assert 'const TOOL_NAME = "hermes_acknowledge_intake";' in mcp
    assert "harness_acknowledge_intake" not in mcp


def test_two_unrecognised_entries_are_never_made_equal() -> None:
    """``same_channel_entry`` compares by exact text beyond the two
    accepted spellings: two DIFFERENT unknown entries that both
    canonicalise to ``None`` stay different -- it can never fail open."""

    assert same_channel_entry(CHANNEL_ENTRY, LEGACY_CHANNEL_ENTRY)
    assert same_channel_entry("server:x", "server:x")
    assert not same_channel_entry("server:x", "server:y")
    assert not same_channel_entry(CHANNEL_ENTRY, "server:y")


def test_the_manifest_name_is_content_bound_so_it_needs_no_canonicalisation(
    tmp_path: Path,
) -> None:
    """Why ``manifest_name`` is still compared exactly: ``package.json``
    lives inside the digested package root, so a sidecar whose manifest
    was renamed is a different ``dist_tree_sha256`` -- a check the gate
    runs BEFORE the manifest check, and every rebind/adopt/restore
    comparison makes alongside it. A manifest-name difference can never
    reach a comparison with the content otherwise equal, so a spelling
    rule for it would be a guard for a case that cannot occur."""

    from hermes_orchestrator.channel_trust import _dist_tree_sha256

    root = tmp_path / "pkg"
    (root / "dist").mkdir(parents=True)
    (root / "dist" / "main.js").write_text("x", encoding="utf-8")
    (root / "package.json").write_text(
        json.dumps({"name": LEGACY_CHANNEL_SERVER_NAME}), encoding="utf-8"
    )
    before = _dist_tree_sha256(root)
    (root / "package.json").write_text(
        json.dumps({"name": CHANNEL_SERVER_NAME}), encoding="utf-8"
    )
    assert _dist_tree_sha256(root) != before


# --------------------------------------------------------------------
# argv, dialog and prompt matcher -- both directions, fail closed
# --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("template_entry", "live_entry"),
    [
        (LEGACY_CHANNEL_ENTRY, CHANNEL_ENTRY),
        (CHANNEL_ENTRY, LEGACY_CHANNEL_ENTRY),
        (CHANNEL_ENTRY, CHANNEL_ENTRY),
        (LEGACY_CHANNEL_ENTRY, LEGACY_CHANNEL_ENTRY),
    ],
)
def test_argv_template_matches_across_the_rename(
    template_entry: str, live_entry: str
) -> None:
    assert _argv_matches_template(
        _argv_with(live_entry), _argv_with(template_entry), session_id=SESSION
    )


@pytest.mark.parametrize("template_entry", [CHANNEL_ENTRY, LEGACY_CHANNEL_ENTRY])
def test_argv_template_still_refuses_any_other_channel(template_entry: str) -> None:
    assert not _argv_matches_template(
        _argv_with("server:other-control"),
        _argv_with(template_entry),
        session_id=SESSION,
    )


@pytest.mark.parametrize("entry", [CHANNEL_ENTRY, LEGACY_CHANNEL_ENTRY])
def test_the_dialog_is_valid_under_either_spelling(entry: str) -> None:
    assert displayed_channel_entries_valid(_dialog(entry))


def test_a_dialog_showing_both_spellings_is_still_two_entries() -> None:
    both = _dialog(CHANNEL_ENTRY).replace(
        f"  - {CHANNEL_ENTRY}\n",
        f"  - {CHANNEL_ENTRY}\n  - {LEGACY_CHANNEL_ENTRY}\n",
    )
    assert not displayed_channel_entries_valid(both)


@pytest.mark.parametrize("stored", [APPROVED_PROMPT_PATTERN, LEGACY_PROMPT_PATTERN])
@pytest.mark.parametrize("displayed", [CHANNEL_ENTRY, LEGACY_CHANNEL_ENTRY])
def test_a_stored_prompt_pattern_reads_a_dialog_of_either_spelling(
    stored: str, displayed: str
) -> None:
    matcher = compatible_prompt_matcher(stored)
    assert matcher is not None
    assert len(re.findall(matcher, _dialog(displayed))) == 1


def test_the_compatible_matcher_still_refuses_any_other_channel() -> None:
    matcher = compatible_prompt_matcher(LEGACY_PROMPT_PATTERN)
    assert matcher is not None
    assert re.search(matcher, _dialog("server:other-control")) is None
    other = PROMPT_GAP.join(
        re.escape(m)
        for m in (*_MARKERS_BEFORE[:1], "server:other", *_MARKERS_BEFORE[2:])
    )
    assert compatible_prompt_matcher(other) is None


# --------------------------------------------------------------------
# Capture with one spelling, gate with the other: SAME operation and
# SAME durable identity
# --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("captured", "stored_pattern", "presented"),
    [
        # An anchor captured before INFRA-394, a launch after it.
        (LEGACY_CHANNEL_ENTRY, LEGACY_PROMPT_PATTERN, CHANNEL_ENTRY),
        # An anchor captured after INFRA-394, a seat still launched
        # (or restored) with the old composition.
        (CHANNEL_ENTRY, APPROVED_PROMPT_PATTERN, LEGACY_CHANNEL_ENTRY),
    ],
    ids=["captured-old-gated-new", "captured-new-gated-old"],
)
def test_capture_with_one_spelling_and_gate_with_the_other_confirms_once(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
    captured: str,
    stored_pattern: str,
    presented: str,
) -> None:
    package_root, entry_path = package
    anchor = _capture_with(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        entry=captured,
        prompt_pattern=stored_pattern,
    )
    # The row is exactly what a capture under that spelling wrote --
    # nothing is rewritten in place.
    assert anchor.channel_entry == captured
    assert anchor.prompt_pattern == stored_pattern

    screen = _dialog(presented)
    gate, confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=screen
    )
    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        argv=_argv_with(presented),
        screen_text=screen,
    )

    assert result.confirmed is True, result.first_failure
    assert result.anchor_id == anchor.anchor_id
    assert confirm.calls == 1
    # Same durable identity: the claim's dedup key names the anchor and
    # the seat coordinates -- never the spelling.
    [claim] = database.execute(
        "SELECT dedup_key FROM control_operations "
        "WHERE kind = 'channel.confirm_claimed'"
    ).fetchall()
    assert str(claim["dedup_key"]) == (
        f"channel.confirm:{anchor.anchor_id}:{WORKSPACE}:{SURFACE}:{SESSION}"
    )


def test_the_two_spellings_share_one_at_most_once_claim(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    """Confirming with the new spelling consumes the claim the old
    spelling would need: a replay presenting the other spelling is the
    SAME claim and is refused, never a second Enter."""

    package_root, entry_path = package
    _capture_with(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        entry=LEGACY_CHANNEL_ENTRY,
        prompt_pattern=LEGACY_PROMPT_PATTERN,
    )
    first_screen = _dialog(CHANNEL_ENTRY)
    gate, confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=first_screen
    )
    first = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        argv=_argv_with(CHANNEL_ENTRY),
        screen_text=first_screen,
    )
    assert first.confirmed is True

    replay_screen = _dialog(LEGACY_CHANNEL_ENTRY)
    replay_gate, replay_confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=replay_screen
    )
    replay = _evaluate(
        replay_gate,
        entry_path=entry_path,
        package_root=package_root,
        argv=_argv_with(LEGACY_CHANNEL_ENTRY),
        screen_text=replay_screen,
    )
    assert replay.confirmed is False
    assert replay.first_failure == "confirm_already_claimed"
    assert confirm.calls + replay_confirm.calls == 1


def test_a_launch_carrying_both_spellings_is_refused(
    database: Database,
    events: EventStore,
    anchors: ChannelTrustAnchors,
    control: ControlOperations,
    package: tuple[Path, Path],
    seeded_cell: None,
) -> None:
    package_root, entry_path = package
    _capture_with(
        anchors,
        package_root=package_root,
        entry_path=entry_path,
        entry=LEGACY_CHANNEL_ENTRY,
        prompt_pattern=LEGACY_PROMPT_PATTERN,
    )
    argv = [*_argv_with(CHANNEL_ENTRY), LEGACY_CHANNEL_ENTRY]
    screen = _dialog(CHANNEL_ENTRY)
    gate, confirm, _ = _make_gate(
        database, events, anchors, control, screen_text=screen
    )
    result = _evaluate(
        gate,
        entry_path=entry_path,
        package_root=package_root,
        argv=argv,
        screen_text=screen,
    )
    assert result.confirmed is False
    assert result.first_failure == "channel_entry_single"
    assert confirm.calls == 0


def test_capture_still_refuses_an_entry_that_is_neither_spelling(
    anchors: ChannelTrustAnchors, package: tuple[Path, Path]
) -> None:
    package_root, entry_path = package
    with pytest.raises(TrustRefused, match="channel_entry must be one of"):
        _capture_with(
            anchors,
            package_root=package_root,
            entry_path=entry_path,
            entry="server:other-control",
            prompt_pattern=APPROVED_PROMPT_PATTERN,
        )


# --------------------------------------------------------------------
# A seat launched before the rename: its generated config still reads
# --------------------------------------------------------------------

_IDENTITY = {
    "SOCKET": "/state/channels/hub.sock",
    "PROJECT": "demo",
    "CELL": "cell-demo",
    "SESSION": SESSION,
    "PROFILE": "max-b",
    "GENERATION": "3",
    "CAPABILITY_FILE": "/state/channels/cap",
}


def _legacy_env() -> dict[str, str]:
    return {f"{LEGACY_CONTROL_ENV_PREFIX}{k}": v for k, v in _IDENTITY.items()}


def test_the_launcher_writes_both_prefixes_with_identical_values() -> None:
    env = control_env(_IDENTITY)
    for suffix, value in _IDENTITY.items():
        assert env[f"{CONTROL_ENV_PREFIX}{suffix}"] == value
        assert env[f"{LEGACY_CONTROL_ENV_PREFIX}{suffix}"] == value
    assert len(env) == 2 * len(_IDENTITY)


@pytest.mark.parametrize(
    "env",
    [
        pytest.param(_legacy_env(), id="written-before-the-rename"),
        pytest.param(control_env(_IDENTITY), id="written-after-the-rename"),
        pytest.param(
            {f"{CONTROL_ENV_PREFIX}{k}": v for k, v in _IDENTITY.items()},
            id="new-prefix-only",
        ),
    ],
)
def test_a_config_of_either_generation_is_the_canonical_identity(
    env: dict[str, str],
) -> None:
    assert control_env_matches(env, _IDENTITY)
    for suffix, value in _IDENTITY.items():
        assert read_control_env(env, suffix) == value


def test_the_env_check_is_as_strict_as_the_literal_comparison_it_replaced() -> None:
    disagreeing = control_env(_IDENTITY)
    disagreeing[f"{LEGACY_CONTROL_ENV_PREFIX}SESSION"] = "someone-else"
    assert not control_env_matches(disagreeing, _IDENTITY)
    extra = {**_legacy_env(), f"{LEGACY_CONTROL_ENV_PREFIX}EXTRA": "x"}
    assert not control_env_matches(extra, _IDENTITY)
    missing = _legacy_env()
    del missing[f"{LEGACY_CONTROL_ENV_PREFIX}CELL"]
    assert not control_env_matches(missing, _IDENTITY)
    assert not control_env_matches(None, _IDENTITY)


def test_the_new_prefix_wins_when_both_are_present() -> None:
    new_name, old_name = control_env_names("CELL")
    env = {new_name: "new", old_name: "old"}
    assert read_control_env(env, "CELL") == "new"


@pytest.mark.parametrize("key", [CHANNEL_SERVER_NAME, LEGACY_CHANNEL_SERVER_NAME])
def test_either_server_key_is_the_one_control_server(key: str) -> None:
    entry = {"type": "stdio"}
    assert sole_control_server({key: entry}) == (key, entry)


def test_two_control_servers_or_a_foreign_one_are_not_harness_generated() -> None:
    assert (
        sole_control_server({CHANNEL_SERVER_NAME: {}, LEGACY_CHANNEL_SERVER_NAME: {}})
        is None
    )
    assert sole_control_server({"other-control": {}}) is None
    assert sole_control_server([]) is None


def test_the_generated_config_presents_harness_control(tmp_path: Path) -> None:
    from hermes_orchestrator.channel_hub import ChannelCapabilities, ChannelLauncher

    database = Database.open(tmp_path / "state.db")
    try:
        state_dir = tmp_path / "state"
        entry = tmp_path / "main.js"
        entry.write_text("", encoding="utf-8")
        node = tmp_path / "node"
        node.write_text("", encoding="utf-8")
        launcher = ChannelLauncher(
            state_dir=state_dir,
            capabilities=ChannelCapabilities(database=database, state_dir=state_dir),
            sidecar_entry=entry,
            node_binary=node,
        )
        path = launcher.generate(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-b",
            generation=3,
        )
    finally:
        database.close()
    document = json.loads(path.read_text(encoding="utf-8"))
    assert list(document["mcpServers"]) == [CHANNEL_SERVER_NAME]
    env = document["mcpServers"][CHANNEL_SERVER_NAME]["env"]
    assert read_control_env(env, "SESSION") == SESSION
    new_name, old_name = control_env_names("SESSION")
    assert env[new_name] == env[old_name]


def test_the_composed_launch_line_presents_harness_control() -> None:
    from hermes_orchestrator.cmux_surfaces import (
        _CLASSIC_COMMAND,
        classic_channel_command,
    )

    command = classic_channel_command(
        SESSION, resume=True, channel_config=Path(CONFIG_PATH)
    )
    assert command.endswith(f"--dangerously-load-development-channels {CHANNEL_ENTRY}")
    assert _CLASSIC_COMMAND.fullmatch(command)
    # A command composed before the rename is still a valid command.
    assert _CLASSIC_COMMAND.fullmatch(
        command.replace(CHANNEL_ENTRY, LEGACY_CHANNEL_ENTRY)
    )
    assert not _CLASSIC_COMMAND.fullmatch(
        command.replace(CHANNEL_ENTRY, "server:other-control")
    )
