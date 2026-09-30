"""Durable trust-anchor state machine for the dev-channel confirmation.

INFRA-197 (v5.1 amendment, operator decision
``infra-197-trusted-channel-auto-approval-20260830-v1``): after ONE exact
manual trust event of ONE exact ``harness-control`` development-channel
build, a narrowly scoped automatic confirmation may stand in for Claude
Code's per-launch development-channel dialog — and nothing broader. A
:class:`ChannelTrustAnchor` durably records every fact that one manual
trust event proved true: the canonical entry path and its owning uid
(no symlink substitution tolerated anywhere on that chain), the exact
packaged content (an entry sha256 plus a deterministic dist-tree
digest), the plugin's own manifest name/version, the fixed channel
entry, the build timestamp, the exact ``claude`` launch argument
template, the exact cmux workspace/surface/session/profile binding, and
the exact confirmation prompt shape.

:class:`ChannelTrustGate` is the fail-closed re-derivation: every bound
field is re-measured live and compared against the active anchor for
the cell, in a fixed order, stopping at the first mismatch. The prompt
evidence is never arbitrary regex and never a caller-chosen marker
set: the ONLY honored matcher is the one derived from the code-owned
:data:`APPROVED_PROMPT_MARKERS` sequence (exact equality of the
derived markers, at capture, complete_prompt, and evaluation alike).
A full match first records a durable at-most-once
``channel.confirm_claimed`` claim (the live-dedup unique index is the
CAS binding anchor + workspace + surface + launch session), then — Sol
correction a9cc6d5f packet 3 — re-reads the exact bound surface and
fully re-validates the approved dialog IMMEDIATELY before the keypress
(any final-boundary anomaly sends no key and records a durable
non-success refusal while the retained claim blocks blind retry), then
calls the injected ``confirm`` collaborator exactly once, then records
the ``channel.auto_confirmed`` completion receipt carrying the match
evidence — or, when the keypress or its receipt fails after the claim,
an explicit durable ``channel.confirm_ambiguous`` state that reports
``confirmed=False`` (every ambiguous outcome is a non-success verdict)
while the retained claim prevents any blind retry. Any mismatch,
drift, ambiguity, missing anchor,
refused claim, or measurement exception fails closed with a durable
``channel.approval_required`` receipt whose reason starts with
``CHANNEL CONFIRMATION REQUIRED`` and never calls ``confirm``. There is no
generic keystroke or prompt-approval capability here: ``confirm`` and
``read_screen`` are opaque callables the caller (the lead, at wiring
time) binds to the exact validated surface — this module never chooses
a target and never imports cmux.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.channel_names import (
    CHANNEL_ENTRIES,
    CHANNEL_ENTRY,
    canonical_channel_entry,
    is_channel_entry,
)
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.launch_packages import MODEL_PATTERN
from hermes_orchestrator.managed_launches import lead_seat_row
from hermes_orchestrator.process_identity import (
    WhichResolver,
    default_claude_which,
)

# The fixed harness-control development-channel entry, and the ONE
# canonicalisation that accepts the pre-INFRA-394 ``server:hermes-control``
# spelling as the same entry -- see the ``channel_names`` module.
# ``cmux_surfaces.CHANNEL_ENTRY`` is the same import, not a mirrored
# literal: this module still never imports cmux or anything that does,
# and ``channel_names`` imports nothing at all.

_DEV_CHANNEL_FLAG = "--dangerously-load-development-channels"
_LEGACY_CHANNELS_FLAG = "--channels"
_MCP_CONFIG_PATH = re.compile(r"^/[A-Za-z0-9._/-]+\.mcp\.json$")

# The two Harness-owned ways to name one seat's Claude session on the
# launch line: ``--resume <uuid>`` for a seat resumed into an existing
# session, ``--session-id <uuid>`` for a genuinely new one. They are
# interchangeable ONLY where the flag is immediately followed by the
# session-UUID slot — see :func:`_argv_matches_template`.
_SESSION_SELECTOR_FLAGS = frozenset({"--resume", "--session-id"})

# INFRA-491: the model a seat runs is operator policy, not identity --
# the operator changes models per pane (``/model``, or a relaunch with
# a different ``--model``). The value slot after this flag is a free
# token in :func:`_argv_matches_template`, bounded by the same "safe as
# a bare CLI argument" grammar the launch boundary validates a bound
# model against (``launch_packages.MODEL_PATTERN``).
_MODEL_FLAG = "--model"

# INFRA-263 (reopened, 2026-09-09): before INFRA-291 every managed seat
# was launched by cmux's ``cmux-claude-wrapper``, which injected its own
# lifecycle hooks as one ``--settings <json>`` argv pair. INFRA-291's
# managed launch disables that wrapper (``CMUX_CLAUDE_HOOKS_DISABLED=1``)
# and supplies the equivalent hooks through the profile's managed
# settings.json, so a rotation-produced replacement's argv legitimately
# LACKS the pair while the packaged channel content is byte-identical.
# The ONE bounded substitution below recognizes exactly that retired
# pair -- a JSON document whose every hook shells out to the cmux
# binary's own ``hooks`` subcommands and nothing else -- and only when
# the caller proves the replacement is a managed launch. Anything else
# under ``--settings`` is arbitrary drift and still refuses.
_WRAPPER_SETTINGS_FLAG = "--settings"
_WRAPPER_HOOK_COMMAND = re.compile(
    r'^"?\$\{CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux\}"? hooks [a-z][a-z -]*$'
)
_WRAPPER_SETTINGS_TOP_KEYS = frozenset({"preferredNotifChannel", "hooks"})
_WRAPPER_HOOK_ENTRY_KEYS = frozenset({"type", "command", "timeout", "async"})


def is_cmux_wrapper_settings(token: str) -> bool:
    """Whether ``token`` is exactly the cmux wrapper's injected hook
    settings document: a JSON object with only ``preferredNotifChannel``
    and/or ``hooks``, every hook a ``command`` that runs the cmux
    binary's own ``hooks`` subcommand. Fail-closed: any other key,
    hook type, or command shape is NOT the wrapper's document."""

    try:
        payload = json.loads(token)
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, dict) or not payload:
        return False
    if not set(payload) <= _WRAPPER_SETTINGS_TOP_KEYS:
        return False
    hooks = payload.get("hooks", {})
    if not isinstance(hooks, dict):
        return False
    for groups in hooks.values():
        if not isinstance(groups, list):
            return False
        for group in groups:
            if not isinstance(group, dict) or not set(group) <= {"matcher", "hooks"}:
                return False
            entries = group.get("hooks", [])
            if not isinstance(entries, list) or not entries:
                return False
            for entry in entries:
                if not isinstance(entry, dict):
                    return False
                if not set(entry) <= _WRAPPER_HOOK_ENTRY_KEYS:
                    return False
                if entry.get("type") != "command":
                    return False
                command = entry.get("command")
                if not isinstance(command, str):
                    return False
                if _WRAPPER_HOOK_COMMAND.fullmatch(command) is None:
                    return False
    return True


def template_without_wrapper_settings(
    template: Sequence[str],
) -> tuple[str, ...] | None:
    """``template`` with its single cmux-wrapper ``--settings <json>``
    pair removed, or ``None`` when the template carries no such pair
    (nothing to retire)."""

    tokens = tuple(str(token) for token in template)
    for index in range(len(tokens) - 1):
        if tokens[index] == _WRAPPER_SETTINGS_FLAG and is_cmux_wrapper_settings(
            tokens[index + 1]
        ):
            return tokens[:index] + tokens[index + 2 :]
    return None


# INFRA-579 S4: the one executable name the binary-path migration
# recognizes. Managed launches spell the Claude binary either bare
# (``claude``, resolved through PATH by ``env``) or as its absolute
# install path (``/Users/<u>/.local/bin/claude``); the process argv the
# matcher compares (``psutil`` cmdline, where ``env``'s own VAR=value
# prefix never appears) keeps whichever spelling the launch used.
_CLAUDE_BINARY_NAME = "claude"

#: The named launch-shape migrations a PROVEN managed launch may carry
#: an anchor across; on any of them the successor anchor persists a
#: new trusted baseline (:func:`migrated_template`).
TEMPLATE_MIGRATIONS = frozenset(
    {"wrapper_settings_retired", "binary_path_canonicalized"}
)


def _absolute_binary_spelling(
    live_token: str, template_token: str, *, which: WhichResolver
) -> str | None:
    """The absolute spelling when the binary slots differ exactly by the
    observed shape: one side the bare ``claude``, the other a normalized
    absolute path named ``claude``, both resolving (per the managed
    executable resolver, over the code-owned search path) with the
    absolute side exactly the resolver's answer. ``None`` for any other
    name, a relative path, any other absolute spelling of the same file,
    two different absolute paths, or an unresolvable binary."""

    spellings = {live_token, template_token}
    if _CLAUDE_BINARY_NAME not in spellings or len(spellings) != 2:
        return None
    [absolute] = spellings - {_CLAUDE_BINARY_NAME}
    # Exactly the path the managed resolver answers for bare ``claude``:
    # a symlink elsewhere to the same file, a versioned real file, or a
    # ``//``-prefixed spelling is not the absolute spelling of this launch.
    if not absolute.startswith("/") or which(_CLAUDE_BINARY_NAME) != absolute:
        return None
    return absolute


def _binary_path_migration(
    argv: Sequence[str],
    template: Sequence[str],
    *,
    session_id: str,
    which: WhichResolver,
) -> str | None:
    """The absolute binary spelling when ``argv`` matches ``template``
    with ONLY the binary slot (index 0) respelled per
    :func:`_absolute_binary_spelling`, else ``None``."""

    if not argv or len(argv) != len(template):
        return None
    absolute = _absolute_binary_spelling(str(argv[0]), str(template[0]), which=which)
    if absolute is None:
        return None
    respelled = (str(argv[0]), *(str(token) for token in template[1:]))
    if not _argv_matches_template(argv, respelled, session_id=session_id):
        return None
    return absolute


def argv_template_match(
    argv: Sequence[str],
    template: Sequence[str],
    *,
    session_id: str,
    wrapper_settings_retired: bool = False,
    allow_binary_migration: bool = False,
    which: WhichResolver | None = None,
) -> str | None:
    """How ``argv`` matches ``template``: ``"exact"`` under the bounded
    identity substitutions alone, a named migration from
    :data:`TEMPLATE_MIGRATIONS`, or ``None`` (drift).

    ``wrapper_settings_retired`` is the caller's durable proof that the
    replacement is a MANAGED launch (``managed_launches`` row with
    ``CMUX_CLAUDE_HOOKS_DISABLED=1``); every migration requires it.

    * ``"wrapper_settings_retired"`` (INFRA-263): matches only after
      the template's cmux-wrapper ``--settings`` pair is removed.
    * ``"binary_path_canonicalized"`` (INFRA-579 S4): matches only
      after the binary slot (argv[0]) is respelled between bare
      ``claude`` and a normalized absolute ``.../claude`` that resolve
      to the same real file (``which`` defaults to the code-owned
      managed search path). Honored only with
      ``allow_binary_migration``, which ONLY the anchor carry-forwards
      (:meth:`ChannelTrustAnchors.rebind` / ``adopt``) pass: the
      gate, restore and seat-workspace checks never migrate.

    Exactly one migration per match; a combination refuses."""

    if _argv_matches_template(argv, template, session_id=session_id):
        return "exact"
    if not wrapper_settings_retired:
        return None
    stripped = template_without_wrapper_settings(template)
    if stripped is not None and _argv_matches_template(
        argv, stripped, session_id=session_id
    ):
        return "wrapper_settings_retired"
    if allow_binary_migration and (
        _binary_path_migration(
            argv,
            template,
            session_id=session_id,
            which=which or default_claude_which,
        )
        is not None
    ):
        return "binary_path_canonicalized"
    return None


def migrated_template(
    match: str | None, argv: Sequence[str], template: Sequence[str]
) -> tuple[str, ...]:
    """The successor anchor's trusted template for a carry-forward that
    matched as ``match``: the predecessor's template verbatim on an
    exact match; after any named migration the replacement's own live
    argv (keeping its binary spelling, so the strict gate that runs next
    compares equal). Readers that choose or normalize the binary
    spelling compare through
    :func:`~hermes_orchestrator.process_identity.claude_tokens_same_executable`."""

    if match in TEMPLATE_MIGRATIONS:
        return tuple(str(token) for token in argv)
    return tuple(str(token) for token in template)


# The one prompt-matcher shape the gate ever honors (Sol corrections
# b4b545f3 packet 4 and f0a5a403 packet 3): the ``re.escape``'d markers
# of :data:`APPROVED_PROMPT_MARKERS` — exactly those literals, in
# exactly that order — joined by this exact bounded gap. Anything else
# (arbitrary caller-chosen marker sets included, even normalized ones
# naming :data:`CHANNEL_ENTRY`) refuses at capture and fails closed at
# evaluation.
PROMPT_MATCHER_GAP = r"[\s\S]{0,4000}?"

# The operator-approved confirmation dialog, as a CODE-OWNED contract:
# the exact four marker literals genuine harness-control development-
# channel confirmation dialogs produce, in order. This sequence — not
# any caller-supplied evidence — defines the only prompt shape that can
# ever authorize Enter; capture, complete_prompt, and evaluation all
# require exact equality of the derived marker sequence with it (the
# channel-entry marker under :func:`canonical_channel_entry`, so the
# pre-INFRA-394 spelling is the SAME marker, never a different one).
APPROVED_PROMPT_MARKERS = (
    "Loading development channels",
    CHANNEL_ENTRY,
    "I am using this for local development",
    "Enter to confirm",
)
APPROVED_PROMPT_PATTERN = PROMPT_MATCHER_GAP.join(
    re.escape(marker) for marker in APPROVED_PROMPT_MARKERS
)


class TrustRefused(ValueError):
    """The requested trust-anchor operation violates the state machine's
    contract (wrong channel entry, symlink substitution, an already
    active anchor, and similar)."""


@dataclass(frozen=True, slots=True)
class ChannelTrustAnchor:
    """One durable anchor binding every fact one manual trust event
    proved true for one cell's development-channel launch."""

    anchor_id: str
    cell_id: str
    profile_alias: str
    canonical_entry_path: str
    entry_owner_uid: int
    entry_sha256: str
    dist_tree_sha256: str
    manifest_name: str
    manifest_version: str
    channel_entry: str
    build_mtime: str
    launch_argv_template: tuple[str, ...]
    workspace_uuid: str
    surface_uuid: str
    session_id: str
    prompt_pattern: str | None
    state: str
    created_at: str
    retired_at: str | None


@dataclass(frozen=True, slots=True)
class TrustVerdict:
    """The bounded outcome of one :meth:`ChannelTrustGate.evaluate` call."""

    confirmed: bool
    anchor_id: str | None = None
    first_failure: str | None = None
    receipt_operation_id: str | None = None


def _require_no_symlinks(entry_path: Path, dist_root: Path) -> None:
    """Refuse if ``entry_path`` or any directory between it and
    ``dist_root`` (both ends inclusive) is a symlink.

    Every level is checked with ``lstat`` (via :meth:`Path.is_symlink`),
    never a resolving ``stat`` — a symlinked entry or a symlinked
    intermediate directory refuses even though a resolved stat would
    silently follow it to different bytes. No symlink substitution is
    tolerated anywhere on the chain.
    """

    if dist_root != entry_path and dist_root not in entry_path.parents:
        raise TrustRefused(
            f"{entry_path} is not inside the channel package root {dist_root}"
        )
    current = entry_path
    while True:
        if current.is_symlink():
            raise TrustRefused(
                f"{current} is a symlink; no symlink substitution is tolerated"
            )
        if current == dist_root:
            return
        current = current.parent


def _dist_tree_sha256(root: Path) -> str:
    """A deterministic digest over every file under ``root``.

    Relative paths sort first, then each path plus that file's own
    sha256 hexdigest feeds one running digest — any addition, removal,
    rename, or content rewrite anywhere in the tree changes the result.
    """

    digest = hashlib.sha256()
    relative_paths = sorted(
        str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()
    )
    for relative_path in relative_paths:
        file_sha256 = hashlib.sha256((root / relative_path).read_bytes()).hexdigest()
        digest.update(relative_path.encode())
        digest.update(file_sha256.encode())
    return digest.hexdigest()


def _read_manifest(package_root: Path) -> tuple[str, str]:
    """The exact ``name``/``version`` of the ``package.json`` at the
    channel package root; a missing key or file propagates as-is."""

    manifest = json.loads((package_root / "package.json").read_text(encoding="utf-8"))
    return str(manifest["name"]), str(manifest["version"])


def _unescape_literal(segment: str) -> str | None:
    """The literal text of one ``re.escape``'d segment, or ``None`` on
    a malformed trailing escape. The caller must still round-trip the
    result through ``re.escape`` — that comparison, not this walk, is
    what refuses unescaped metacharacters and non-normalized escapes."""

    characters: list[str] = []
    index = 0
    while index < len(segment):
        if segment[index] == "\\":
            if index + 1 >= len(segment):
                return None
            characters.append(segment[index + 1])
            index += 2
        else:
            characters.append(segment[index])
            index += 1
    return "".join(characters)


def _fixed_prompt_segments(prompt_pattern: str) -> tuple[str, ...] | None:
    """:data:`APPROVED_PROMPT_MARKERS` when ``prompt_pattern`` is the
    approved fixed normalized prompt matcher, ``None`` for anything
    else.

    Every segment between the exact :data:`PROMPT_MATCHER_GAP`
    separators must round-trip through ``re.escape`` as a literal, and
    the derived marker sequence must equal
    :data:`APPROVED_PROMPT_MARKERS` EXACTLY — extra markers, fewer
    markers, different literals, or a different order all return
    ``None``. Caller-chosen marker sets are never honored, and legacy
    stored patterns (arbitrary or even invalid regex) fail this walk
    without ever being compiled — fail closed, never crash.
    """

    segments = prompt_pattern.split(PROMPT_MATCHER_GAP)
    literals: list[str] = []
    for segment in segments:
        literal = _unescape_literal(segment)
        if literal is None or re.escape(literal) != segment:
            return None
        # INFRA-394: a pattern stored before the channel started
        # presenting as ``harness-control`` carries the old entry
        # token. It is the SAME marker, so it canonicalizes here and
        # the sequence comparison below stays an exact equality — a
        # pattern naming any OTHER ``server:<name>`` still fails it.
        literals.append(canonical_channel_entry(literal) or literal)
    if tuple(literals) != APPROVED_PROMPT_MARKERS:
        return None
    return tuple(literals)


def same_channel_entry(left: object, right: object) -> bool:
    """Whether two recorded channel entries name the same channel.

    Identical text always does. Beyond that, ONLY the two accepted
    spellings of this control channel do (INFRA-394), via
    :func:`canonical_channel_entry` — two values that both canonicalize
    to ``None`` are NOT made equal by this, so an unrecognised entry
    still compares only by exact text and still refuses."""

    if left == right:
        return True
    canonical = canonical_channel_entry(left)
    return canonical is not None and canonical == canonical_channel_entry(right)


def _marker_alternatives(marker: str) -> str:
    """One marker's regex source: the escaped literal, except the
    channel-entry marker, which becomes an alternation over every
    accepted spelling so one matcher reads a dialog displaying
    either."""

    if canonical_channel_entry(marker) is None:
        return re.escape(marker)
    return "(?:" + "|".join(re.escape(entry) for entry in CHANNEL_ENTRIES) + ")"


def compatible_prompt_matcher(prompt_pattern: str) -> str | None:
    """The one matcher an anchor's stored ``prompt_pattern``
    authorizes, or ``None`` when that stored pattern is not the
    approved fixed matcher.

    Identical to the stored pattern in every position but one: the
    channel-entry marker matches either accepted spelling. That is what
    lets an anchor captured before INFRA-394 (``server:hermes-control``
    in its stored pattern) evaluate a live dialog displaying
    ``server:harness-control``, and an anchor captured after it read a
    seat still launched with the old spelling. Nothing else widens:
    the marker sequence, its order, and the bounded gap are still
    required exactly, so an arbitrary or legacy-shaped pattern still
    returns ``None`` and the gate still fails closed."""

    markers = _fixed_prompt_segments(prompt_pattern)
    if markers is None:
        return None
    return PROMPT_MATCHER_GAP.join(_marker_alternatives(marker) for marker in markers)


def _validate_prompt_pattern(prompt_pattern: str) -> None:
    if not prompt_pattern:
        raise TrustRefused("prompt_pattern must be non-empty")
    if _fixed_prompt_segments(prompt_pattern) is None:
        raise TrustRefused(
            "prompt_pattern is not the approved fixed normalized prompt "
            "matcher: the code-owned approved marker sequence "
            f"{APPROVED_PROMPT_MARKERS!r} joined by "
            f"{PROMPT_MATCHER_GAP!r} is required exactly; caller-chosen "
            "marker sets and arbitrary regular-expression evidence are "
            "refused"
        )


_CHANNEL_ENTRY_TOKEN = re.compile(r"server:[A-Za-z0-9._-]+")


def _dialog_region(screen: str) -> str | None:
    """The substring of ``screen`` spanning the displayed confirmation
    dialog: from the first ``"Loading development channels"`` marker
    through the end of the first ``"Enter to confirm"`` marker that
    follows it, inclusive of both boundaries.

    ``None`` when either boundary marker is absent, or the closing
    marker never follows the opening one — callers must treat that as
    "no dialog", never as an empty dialog. Text outside this span —
    most notably an echoed shell launch command sitting above the
    dialog in a full-scrollback capture — is never folded into the
    region.
    """

    start = screen.find(APPROVED_PROMPT_MARKERS[0])
    if start == -1:
        return None
    end_marker = APPROVED_PROMPT_MARKERS[-1]
    end = screen.find(end_marker, start)
    if end == -1:
        return None
    return screen[start : end + len(end_marker)]


def displayed_channel_entries_valid(screen: str) -> bool:
    """Fail-closed structural replacement for counting
    :data:`CHANNEL_ENTRY` across an entire captured screen: exactly
    one channel-entry token (any ``server:<name>`` occurrence) is
    displayed inside the dialog region — the span from
    ``"Loading development channels"`` through ``"Enter to confirm"``,
    see :func:`_dialog_region` — and that one entry is
    :data:`CHANNEL_ENTRY` exactly.

    Returns ``False`` for a missing dialog region, for a second
    displayed control-channel line, and for any other displayed
    ``server:<name>`` entry alike — every one of those is an
    unexpected development-channel entry and must fail closed. A
    ``CHANNEL_ENTRY`` occurrence outside the region — most notably the
    echoed shell launch command's own
    ``--dangerously-load-development-channels server:harness-control``
    argument sitting above the dialog — is never counted.

    INFRA-394: "is :data:`CHANNEL_ENTRY` exactly" is decided by
    :func:`canonical_channel_entry`, so a seat launched before the
    channel started presenting as ``harness-control`` still shows a
    valid dialog. Two displayed entries still refuse even when they are
    the two spellings of this same channel — one launch displays one
    entry.
    """

    region = _dialog_region(screen)
    if region is None:
        return False
    displayed = tuple(_CHANNEL_ENTRY_TOKEN.findall(region))
    if len(displayed) != 1:
        return False
    return canonical_channel_entry(displayed[0]) == CHANNEL_ENTRY


def _is_uuid(token: str) -> bool:
    try:
        uuid.UUID(token)
    except ValueError:
        return False
    return True


def _canonical_uuid(value: object) -> str | None:
    """The canonical text of ``value`` when it parses as a UUID, else
    ``None`` — so a malformed durable row can never compare equal."""

    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _channel_entry_appears_once(argv: Sequence[str]) -> bool:
    """Exactly one channel-loading flag, and it is the fixed dev-channel
    extension carrying :data:`CHANNEL_ENTRY` exactly once.

    INFRA-394: either accepted spelling of the entry satisfies this
    (:func:`canonical_channel_entry`), but only one entry token may
    appear in the whole argv — a launch line carrying both spellings
    is drift and still refuses."""

    dev_flags = [i for i, token in enumerate(argv) if token == _DEV_CHANNEL_FLAG]
    other_flags = [i for i, token in enumerate(argv) if token == _LEGACY_CHANNELS_FLAG]
    if len(dev_flags) != 1 or other_flags:
        return False
    [idx] = dev_flags
    if idx + 1 >= len(argv) or canonical_channel_entry(argv[idx + 1]) != CHANNEL_ENTRY:
        return False
    return sum(1 for token in argv if is_channel_entry(token)) == 1


_RUNTIME_PROMPT_PATH = re.compile(
    r"^(.+/runtimes/)([0-9a-f]{40})(/prompts/claude-lead\.md)$"
)


_RUNTIME_SIDECAR_ENTRY_PATH = re.compile(
    r"^(.+/runtimes/)([0-9a-f]{40})(/channels/hermes-control/dist/src/main\.js)$"
)


def _same_runtime_generation_path(
    pattern: re.Pattern[str], live_token: str, anchored_token: str
) -> bool:
    """``live_token`` and ``anchored_token`` name the same file of two
    immutable runtime generations: same runtime root, same tail, and
    only the 40-hex runtime sha segment may differ.

    INFRA-263 (reopened): the ANCHORED path is historical evidence of
    the runtime the predecessor was launched with; that runtime may
    legitimately have been pruned once a later activation superseded
    it, so it is required to be canonical (no symlink component) but
    NOT to still exist. The LIVE path is what the replacement runs
    with right now and must be a real canonical file.
    """

    live_match = pattern.fullmatch(live_token)
    anchored_match = pattern.fullmatch(anchored_token)
    if (
        live_match is None
        or anchored_match is None
        or live_match.group(1) != anchored_match.group(1)
        or live_match.group(3) != anchored_match.group(3)
    ):
        return False
    live = Path(live_token)
    anchored = Path(anchored_token)
    try:
        return (
            live.resolve() == live
            and anchored.resolve() == anchored
            and live.is_file()
        )
    except OSError:
        return False


def _same_runtime_prompt(live_token: str, template_token: str) -> bool:
    """Allow the managed lead prompt to follow the activated runtime.

    The approval is for the development-channel plugin, not for Fable's
    system prompt. Both argv slots must still be canonical immutable-runtime
    ``claude-lead.md`` paths under the same local runtime root. A process keeps
    the runtime it was launched with even when a later fix is activated, and
    the template's runtime may since have been pruned.
    """

    return _same_runtime_generation_path(
        _RUNTIME_PROMPT_PATH, live_token, template_token
    )


def _sidecar_entry_path_match(live: Path, anchored: str) -> str | None:
    """How the live sidecar entry path matches the anchored one
    (INFRA-579): ``"exact"``, ``"generation"`` (the same entry in
    another immutable runtime generation), or ``None`` (refuse).

    ``runtime.resolve_sidecar_entry`` returns the ACTIVE runtime's
    ``channels/hermes-control/dist/src/main.js``, and every activation
    rebuilds the sidecar there, so both the path and the entry's mtime
    move while the operator-approved program may be byte-identical.
    Only the path's generation segment is tolerated; every content fact
    (owner uid, entry sha256, dist-tree sha256, manifest) is still
    compared exactly by the gate, so a generation whose sidecar bytes
    changed still refuses. On a ``"generation"`` match -- and only
    then -- the gate does not compare ``build_mtime``: the fresh build
    necessarily has a new mtime, and the content digests already bind
    the program. An ``"exact"`` match keeps the strict mtime compare.
    """

    if str(live) == anchored:
        return "exact"
    if _same_runtime_generation_path(_RUNTIME_SIDECAR_ENTRY_PATH, str(live), anchored):
        return "generation"
    return None


_ROLE_PACKAGE_PROMPT_PATH = re.compile(
    r"^(/.+/packages/)([0-9a-f]{64})(/instructions\.md)$"
)
_APPEND_SYSTEM_PROMPT_FILE_FLAG = "--append-system-prompt-file"


def _same_role_package_prompt(live_token: str, template_token: str) -> bool:
    """Allow the role-package instructions to follow a new package hash.

    INFRA-583: a seat launches with ``--append-system-prompt-file
    <state>/packages/<64-hex>/instructions.md``, a content-addressed
    path that changes whenever the role package changes. Like
    :func:`_same_runtime_prompt`, the approval is for the
    development-channel plugin, not for the seat's system prompt, so a
    new package hash must not make the hub refuse the seat's own
    sidecar. Both paths must be canonical ``instructions.md`` paths
    under the SAME absolute packages root; the template's package may
    since have been pruned, but the live one must be a real file.
    """

    live_match = _ROLE_PACKAGE_PROMPT_PATH.fullmatch(live_token)
    template_match = _ROLE_PACKAGE_PROMPT_PATH.fullmatch(template_token)
    if (
        live_match is None
        or template_match is None
        or live_match.group(1) != template_match.group(1)
        or live_match.group(3) != template_match.group(3)
    ):
        return False
    live = Path(live_token)
    template = Path(template_token)
    try:
        return (
            live.resolve() == live
            and template.resolve() == template
            and live.is_file()
        )
    except OSError:
        return False


def _argv_matches_template(
    argv: Sequence[str], template: Sequence[str], *, session_id: str
) -> bool:
    """``argv`` must equal ``template`` token for token, except at
    exactly seven bounded slots:

    * a session-UUID slot (any template token that parses as a UUID) —
      the live token must itself parse as a UUID equal to
      ``session_id``;
    * a config-path slot (any absolute template token ending
      ``.mcp.json``) — the live token must be an absolute,
      metacharacter-free ``/…/<session_id>.mcp.json`` path for that
      same session;
    * a session-selector slot (INFRA-198 blocker 1) — a template token
      that is exactly ``--resume`` or ``--session-id`` may be answered
      by the OTHER of that same pair, and ONLY when the immediately
      following template token is itself a session-UUID slot (that is,
      ``_is_uuid(template[i + 1])``). ``claude --resume <uuid>`` and
      ``claude --session-id <uuid>`` are the two Harness-owned ways to
      name one seat's session — a resumed seat versus a genuinely new
      one — over an otherwise identical launch composition. The
      pairing requirement is what keeps this bounded: the substitution
      is legal only where the flag is immediately consuming the session
      UUID, so an arbitrary flag swap anywhere else in the argv still
      refuses, and the UUID slot itself is still checked against
      ``session_id`` on the next token.
    * the immutable runtime generation in the ``claude-lead.md`` path,
      when both paths are canonical and share the same runtime root.
    * the role-package content hash in the
      ``packages/<64-hex>/instructions.md`` path (INFRA-583), only as
      the value of ``--append-system-prompt-file`` in both argvs, when
      both paths are canonical and share the same packages root.
    * the development-channel entry slot (INFRA-394) — a template
      token that is an accepted channel entry may be answered by the
      other accepted spelling of that SAME entry, because the channel
      began presenting as ``server:harness-control`` while anchors
      captured before it record ``server:hermes-control``. The
      substitution is the single :func:`canonical_channel_entry`
      equality both ends of the trust contract use; any other
      ``server:<name>`` canonicalizes to ``None`` and still refuses.
    * the model value slot (INFRA-491) — the template token that
      immediately follows a ``--model`` flag, where the live argv has
      ``--model`` at that same position too, may be any other model
      value that is safe as a bare CLI argument
      (:data:`launch_packages.MODEL_PATTERN`). The model is operator
      policy, not seat identity; the flag itself, its position, and
      the token count are still exact, so adding, removing, or moving
      ``--model`` still refuses.

    Every other difference — token count, order, any other flag,
    value, or path — refuses.
    """

    if len(argv) != len(template):
        return False
    for index, (live_token, template_token) in enumerate(
        zip(argv, template, strict=True)
    ):
        if live_token == template_token:
            continue
        if _is_uuid(template_token):
            if not _is_uuid(live_token) or str(uuid.UUID(live_token)) != session_id:
                return False
            continue
        if template_token.startswith("/") and template_token.endswith(".mcp.json"):
            if _MCP_CONFIG_PATH.fullmatch(live_token) is None:
                return False
            if not live_token.endswith(f"/{session_id}.mcp.json"):
                return False
            continue
        if _same_runtime_prompt(live_token, template_token):
            continue
        if (
            index > 0
            and template[index - 1] == _APPEND_SYSTEM_PROMPT_FILE_FLAG
            and argv[index - 1] == _APPEND_SYSTEM_PROMPT_FILE_FLAG
            and _same_role_package_prompt(live_token, template_token)
        ):
            continue
        template_entry = canonical_channel_entry(template_token)
        if template_entry is not None and (
            canonical_channel_entry(live_token) == template_entry
        ):
            continue
        if (
            template_token in _SESSION_SELECTOR_FLAGS
            and live_token in _SESSION_SELECTOR_FLAGS
            and index + 1 < len(template)
            and _is_uuid(template[index + 1])
        ):
            continue
        if (
            index > 0
            and template[index - 1] == _MODEL_FLAG
            and argv[index - 1] == _MODEL_FLAG
            and MODEL_PATTERN.fullmatch(template_token) is not None
            and MODEL_PATTERN.fullmatch(live_token) is not None
        ):
            continue
        return False
    return True


def _row_to_anchor(row: Any) -> ChannelTrustAnchor:
    return ChannelTrustAnchor(
        anchor_id=str(row["anchor_id"]),
        cell_id=str(row["cell_id"]),
        profile_alias=str(row["profile_alias"]),
        canonical_entry_path=str(row["canonical_entry_path"]),
        entry_owner_uid=int(row["entry_owner_uid"]),
        entry_sha256=str(row["entry_sha256"]),
        dist_tree_sha256=str(row["dist_tree_sha256"]),
        manifest_name=str(row["manifest_name"]),
        manifest_version=str(row["manifest_version"]),
        channel_entry=str(row["channel_entry"]),
        build_mtime=str(row["build_mtime"]),
        launch_argv_template=tuple(
            json.loads(str(row["launch_argv_template_json"]))
        ),
        workspace_uuid=str(row["workspace_uuid"]),
        surface_uuid=str(row["surface_uuid"]),
        session_id=str(row["session_id"]),
        prompt_pattern=(
            None if row["prompt_pattern"] is None else str(row["prompt_pattern"])
        ),
        state=str(row["state"]),
        created_at=str(row["created_at"]),
        retired_at=(None if row["retired_at"] is None else str(row["retired_at"])),
    )


class ChannelTrustAnchors:
    """Capture, retire, and read durable channel-trust anchors.

    At most one anchor is ``active`` per cell — the partial unique
    index enforces it durably; :meth:`capture` also checks it up front
    so a violation refuses with a clear message rather than a bare
    ``sqlite3.IntegrityError``.
    """

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or (lambda: datetime.now(UTC))

    def capture(
        self,
        *,
        cell_id: str,
        profile_alias: str,
        entry_path: Path,
        package_root: Path,
        channel_entry: str,
        launch_argv_template: Sequence[str],
        workspace_uuid: str,
        surface_uuid: str,
        session_id: str,
        prompt_pattern: str | None = None,
        replacing: str | None = None,
    ) -> ChannelTrustAnchor:
        """Record one anchor from a manual trust event's measured facts.

        ``replacing`` (INFRA-475 critique M1) names the cell's current
        active anchor: it is retired in the SAME transaction as the new
        one is captured, so a failed capture never leaves the cell
        without an active anchor.

        Every fact is re-measured from disk here — never trusted from
        the caller — except the identifiers (cell/profile/workspace/
        surface) and the launch argv template, which are the caller's
        own record of what it just launched and confirmed.

        ``prompt_pattern`` may be ``None`` when the manual trust event's
        dialog text could not be recovered (e.g. an alternate-screen TUI
        with no scrollback); the anchor still captures durably with the
        prompt evidence pending, and :meth:`complete_prompt` binds it
        exactly once later. The gate refuses (``prompt_evidence_pending``)
        until it is bound.
        """

        if canonical_channel_entry(channel_entry) is None:
            raise TrustRefused(
                f"channel_entry must be one of {CHANNEL_ENTRIES!r}"
            )
        if prompt_pattern is not None:
            _validate_prompt_pattern(prompt_pattern)
        canonical_session = str(uuid.UUID(str(session_id)))
        entry_path = Path(entry_path)
        package_root = Path(package_root)
        if not entry_path.is_absolute():
            raise TrustRefused("entry_path must be absolute")
        _require_no_symlinks(entry_path, package_root)
        current = self.active_for_cell(cell_id)
        if current is not None and current.anchor_id != replacing:
            raise TrustRefused(
                f"cell {cell_id!r} already has an active channel trust "
                "anchor; retire it first"
            )

        stat = entry_path.stat()
        entry_owner_uid = int(stat.st_uid)
        entry_sha256 = hashlib.sha256(entry_path.read_bytes()).hexdigest()
        dist_tree_sha256 = _dist_tree_sha256(package_root)
        manifest_name, manifest_version = _read_manifest(package_root)
        build_mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()
        argv_template = tuple(str(token) for token in launch_argv_template)

        anchor_id = self._ids()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            if replacing is not None:
                self._retire_in(connection, replacing, stamp=stamp)
            live = connection.execute(
                "SELECT anchor_id FROM channel_trust_anchors "
                "WHERE cell_id = ? AND state = 'active'",
                (cell_id,),
            ).fetchone()
            if live is not None:
                raise TrustRefused(
                    f"cell {cell_id!r} already has an active channel trust "
                    "anchor; retire it first"
                )
            self._insert_captured_anchor(
                connection,
                anchor_id=anchor_id,
                cell_id=cell_id,
                profile_alias=profile_alias,
                entry_path=entry_path,
                entry_owner_uid=entry_owner_uid,
                entry_sha256=entry_sha256,
                dist_tree_sha256=dist_tree_sha256,
                manifest_name=manifest_name,
                manifest_version=manifest_version,
                channel_entry=channel_entry,
                build_mtime=build_mtime,
                launch_argv_template=argv_template,
                workspace_uuid=workspace_uuid,
                surface_uuid=surface_uuid,
                session_id=canonical_session,
                prompt_pattern=prompt_pattern,
                stamp=stamp,
            )
        return self.get(anchor_id)

    def _insert_captured_anchor(
        self,
        connection: sqlite3.Connection,
        *,
        anchor_id: str,
        cell_id: str,
        profile_alias: str,
        entry_path: Path,
        entry_owner_uid: int,
        entry_sha256: str,
        dist_tree_sha256: str,
        manifest_name: str,
        manifest_version: str,
        channel_entry: str,
        build_mtime: str,
        launch_argv_template: Sequence[str],
        workspace_uuid: str,
        surface_uuid: str,
        session_id: str,
        prompt_pattern: str | None,
        stamp: str,
        extra_event_payload: dict[str, Any] | None = None,
    ) -> None:
        """Insert one new ``active`` anchor row and its
        ``channel_trust_anchor.captured`` event, on the caller's own
        open connection/transaction. The one INSERT statement and the
        one captured-event shape :meth:`capture`, :meth:`recover`, and
        the INFRA-263 post-confirmation replacement path all need —
        factored here so the three paths cannot drift apart. Every
        caller remains responsible for its own preceding checks (the
        active-anchor live re-check, any predecessor retirement) and
        for calling this from inside its own ``BEGIN IMMEDIATE``
        transaction.
        """

        connection.execute(
            "INSERT INTO channel_trust_anchors("
            "anchor_id, cell_id, profile_alias, canonical_entry_path, "
            "entry_owner_uid, entry_sha256, dist_tree_sha256, "
            "manifest_name, manifest_version, channel_entry, "
            "build_mtime, launch_argv_template_json, workspace_uuid, "
            "surface_uuid, session_id, prompt_pattern, state, "
            "created_at, retired_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "'active', ?, NULL)",
            (
                anchor_id,
                cell_id,
                profile_alias,
                str(entry_path),
                entry_owner_uid,
                entry_sha256,
                dist_tree_sha256,
                manifest_name,
                manifest_version,
                channel_entry,
                build_mtime,
                json.dumps(list(launch_argv_template), sort_keys=True),
                workspace_uuid,
                surface_uuid,
                session_id,
                prompt_pattern,
                stamp,
            ),
        )
        payload: dict[str, Any] = {
            "cell_id": cell_id,
            "profile_alias": profile_alias,
            "canonical_entry_path": str(entry_path),
            "manifest_name": manifest_name,
            "manifest_version": manifest_version,
            "session_id": session_id,
        }
        if extra_event_payload:
            payload.update(extra_event_payload)
        self._events.append(
            connection,
            EventInput(
                event_type="channel_trust_anchor.captured",
                aggregate_type="channel_trust_anchor",
                aggregate_id=anchor_id,
                payload=payload,
            ),
        )

    def rebind(
        self,
        *,
        cell_id: str,
        profile_alias: str,
        entry_path: Path,
        package_root: Path,
        channel_entry: str,
        launch_argv_template: Sequence[str],
        workspace_uuid: str,
        surface_uuid: str,
        session_id: str,
        wrapper_settings_retired: bool = False,
    ) -> ChannelTrustAnchor:
        """Rotate one anchor in a transaction of its own; the contract
        lives in :meth:`_rebind_in`, which a caller that must commit
        this rotation WITH its own write calls on its open connection.

        ``wrapper_settings_retired`` (INFRA-263 reopened) is the
        caller's proof that the replacement is a MANAGED launch
        (``CMUX_CLAUDE_HOOKS_DISABLED=1`` recorded on its managed
        launch), which permits the one bounded launch-shape
        substitution :func:`argv_template_match` documents."""

        with self._database.transaction() as connection:
            return self._rebind_in(
                connection,
                cell_id=cell_id,
                profile_alias=profile_alias,
                entry_path=entry_path,
                package_root=package_root,
                channel_entry=channel_entry,
                launch_argv_template=launch_argv_template,
                workspace_uuid=workspace_uuid,
                surface_uuid=surface_uuid,
                session_id=session_id,
                wrapper_settings_retired=wrapper_settings_retired,
            )

    def _rebind_in(
        self,
        connection: sqlite3.Connection,
        *,
        cell_id: str,
        profile_alias: str,
        entry_path: Path,
        package_root: Path,
        channel_entry: str,
        launch_argv_template: Sequence[str],
        workspace_uuid: str,
        surface_uuid: str,
        session_id: str,
        wrapper_settings_retired: bool = False,
    ) -> ChannelTrustAnchor:
        """Carry an already-proven anchor forward across a managed
        rotation that changes only the seat's identity/location facts
        (session, surface, workspace, and — on a generation bump — the
        canonical entry path) — never the packaged CONTENT the
        operator's one manual trust event proved true.

        Unlike :meth:`capture`, ``prompt_pattern`` is never a caller
        argument here: the retiring anchor's own bound prompt evidence
        is the only thing that can ever be carried forward, so a
        predecessor whose prompt evidence is still pending
        (``prompt_pattern is None``) refuses outright — there is
        nothing proven to carry.

        Every CONTENT fact re-measured at the new ``entry_path`` /
        ``package_root`` (symlink guard, owner uid, entry sha256,
        dist-tree sha256, manifest name/version, ``channel_entry``)
        must equal the retiring anchor's exactly; any difference is a
        genuinely new trust decision, refused here with zero database
        mutation so the caller's existing manual-dialog fallback is
        the only path forward. ``canonical_entry_path`` and
        ``build_mtime`` are taken from this fresh measurement, never
        the predecessor's.

        The operator-trusted launch composition is a CONTENT fact too
        (Sol correction f7f6471c): ``launch_argv_template`` — the
        replacement seat's live argv — must match the predecessor's
        trusted template under the gate's bounded identity substitutions
        plus the managed lead-prompt path in a new immutable runtime.
        The successor persists the PREDECESSOR's template verbatim, so
        the trusted launch baseline never drifts across any number of
        rotations; any other argv difference is refused with zero
        database mutation and the predecessor stays active.

        A managed account rotation legitimately moves the cell to a
        different healthy profile (Sol correction 531484d2), so
        ``profile_alias`` is not required to equal the predecessor's.
        A different profile is honored only when it is provably
        Harness's own durable selection for this exact seat: the cell's
        single active lead binding — the seat boundary — must name
        exactly this session, profile, workspace, and surface, and its
        bound write-ahead activation intent — the selection Harness
        committed before any external create — must name the same
        session and profile. No binding, a stale or residual one, a
        binding for another session or surface, a binding minted
        outside the intent path, or an intent that never selected this
        profile is arbitrary profile drift: refused with zero database
        mutation, and the predecessor stays active.

        Idempotent no-op: when the active anchor already binds this
        exact session/surface/workspace/path, it is returned unchanged
        — re-ensuring an unrotated seat is never a new trust decision.

        On success, the predecessor is retired and the successor
        captured atomically in one transaction — a concurrent rebind
        or retire of the same predecessor fails closed, exactly as
        :meth:`capture`'s own live double-check does.
        """

        if canonical_channel_entry(channel_entry) is None:
            raise TrustRefused(
                f"channel_entry must be one of {CHANNEL_ENTRIES!r}"
            )
        canonical_session = str(uuid.UUID(str(session_id)))
        entry_path = Path(entry_path)
        package_root = Path(package_root)
        if not entry_path.is_absolute():
            raise TrustRefused("entry_path must be absolute")
        _require_no_symlinks(entry_path, package_root)

        predecessor = self.active_for_cell(cell_id)
        if predecessor is None:
            raise TrustRefused(
                f"cell {cell_id!r} has no active channel trust anchor to "
                "rebind"
            )
        if predecessor.prompt_pattern is None:
            raise TrustRefused(
                f"anchor {predecessor.anchor_id!r} has no bound "
                "prompt_pattern; trust is not yet fully proven and cannot "
                "be carried forward"
            )

        # Sol correction f7f6471c: profile and launch composition are
        # never rebound from caller input. The replacement's argv must
        # equal the predecessor's trusted template token for token
        # except at the existing bounded session-UUID and session-
        # scoped MCP config-path slots — otherwise drift would become
        # the trusted baseline the gate below compares against. Sol
        # correction 531484d2: a different profile is honored only as
        # Harness's own durable selection for this exact seat, proven
        # against the active lead binding and its bound activation
        # intent — never against the caller's argument alone.
        selected_binding_id: str | None = None
        selected_intent_id: str | None = None
        if profile_alias != predecessor.profile_alias:
            selected_binding_id, selected_intent_id = self._selected_replacement(
                cell_id,
                session_id=canonical_session,
                profile_alias=profile_alias,
                workspace_uuid=workspace_uuid,
                surface_uuid=surface_uuid,
            )
        replacement_argv = tuple(str(token) for token in launch_argv_template)
        match = argv_template_match(
            replacement_argv,
            predecessor.launch_argv_template,
            session_id=canonical_session,
            wrapper_settings_retired=wrapper_settings_retired,
            allow_binary_migration=True,
        )
        if match is None:
            raise TrustRefused(
                "the replacement launch argv does not match the retiring "
                f"anchor {predecessor.anchor_id!r}'s trusted launch "
                "template (only session identity, the managed prompt's "
                "immutable runtime generation, the role-package hash, the "
                "--model value, or -- for a proven managed "
                "launch -- the retired cmux-wrapper --settings pair or the "
                "claude binary's bare/absolute spelling may "
                "differ); this is a new trust decision, not a rotation "
                "carry-forward"
            )
        # INFRA-263 (reopened): the trusted launch baseline never drifts
        # across rotations -- EXCEPT for the one recognized migration
        # from the wrapper-injected shape to the managed shape, where
        # the successor persists the replacement's managed argv (the
        # predecessor's template minus the retired pair, identity slots
        # substituted) so every later rotation and the hub's own
        # ownership proof compare against the managed baseline.
        # INFRA-579 S4: the same holds for the binary-path migration.
        successor_template = migrated_template(
            match, replacement_argv, predecessor.launch_argv_template
        )

        if (
            predecessor.session_id == canonical_session
            and predecessor.surface_uuid == surface_uuid
            and predecessor.workspace_uuid == workspace_uuid
            and predecessor.canonical_entry_path == str(entry_path)
        ):
            return predecessor

        stat = entry_path.stat()
        entry_owner_uid = int(stat.st_uid)
        entry_sha256 = hashlib.sha256(entry_path.read_bytes()).hexdigest()
        dist_tree_sha256 = _dist_tree_sha256(package_root)
        manifest_name, manifest_version = _read_manifest(package_root)
        build_mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()

        if (
            entry_sha256 != predecessor.entry_sha256
            or dist_tree_sha256 != predecessor.dist_tree_sha256
            or manifest_name != predecessor.manifest_name
            or manifest_version != predecessor.manifest_version
            or entry_owner_uid != predecessor.entry_owner_uid
            or not same_channel_entry(channel_entry, predecessor.channel_entry)
        ):
            raise TrustRefused(
                "the content re-measured at the new entry path does not "
                f"match the retiring anchor {predecessor.anchor_id!r}; "
                "this is a new trust decision, not a rotation "
                "carry-forward"
            )

        anchor_id = self._ids()
        stamp = self._now().isoformat()
        # The same live double-check pattern capture() uses: a
        # concurrent retire or rebind of this exact predecessor
        # between the read above and this transaction fails closed
        # rather than silently retiring the wrong row.
        live = connection.execute(
            "SELECT anchor_id FROM channel_trust_anchors "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        if live is None or str(live["anchor_id"]) != predecessor.anchor_id:
            raise TrustRefused(
                f"cell {cell_id!r}'s active anchor changed "
                "concurrently; refusing to rebind"
            )
        cursor = connection.execute(
            "UPDATE channel_trust_anchors SET state = 'retired', "
            "retired_at = ? WHERE anchor_id = ? AND state = 'active'",
            (stamp, predecessor.anchor_id),
        )
        if cursor.rowcount != 1:
            raise TrustRefused(
                f"anchor {predecessor.anchor_id!r} is not retireable"
            )
        self._events.append(
            connection,
            EventInput(
                event_type="channel_trust_anchor.retired",
                aggregate_type="channel_trust_anchor",
                aggregate_id=predecessor.anchor_id,
                payload={},
            ),
        )
        connection.execute(
            "INSERT INTO channel_trust_anchors("
            "anchor_id, cell_id, profile_alias, canonical_entry_path, "
            "entry_owner_uid, entry_sha256, dist_tree_sha256, "
            "manifest_name, manifest_version, channel_entry, "
            "build_mtime, launch_argv_template_json, workspace_uuid, "
            "surface_uuid, session_id, prompt_pattern, state, "
            "created_at, retired_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "'active', ?, NULL)",
            (
                anchor_id,
                cell_id,
                profile_alias,
                str(entry_path),
                entry_owner_uid,
                entry_sha256,
                dist_tree_sha256,
                manifest_name,
                manifest_version,
                channel_entry,
                build_mtime,
                json.dumps(list(successor_template), sort_keys=True),
                workspace_uuid,
                surface_uuid,
                canonical_session,
                predecessor.prompt_pattern,
                stamp,
            ),
        )
        self._events.append(
            connection,
            EventInput(
                event_type="channel_trust_anchor.rebound",
                aggregate_type="channel_trust_anchor",
                aggregate_id=anchor_id,
                payload={
                    "cell_id": cell_id,
                    "profile_alias": profile_alias,
                    "canonical_entry_path": str(entry_path),
                    "session_id": canonical_session,
                    "predecessor_anchor_id": predecessor.anchor_id,
                    "predecessor_profile_alias": predecessor.profile_alias,
                    "selected_binding_id": selected_binding_id,
                    "selected_intent_id": selected_intent_id,
                    "launch_template_match": match,
                    "template_migrated": match in TEMPLATE_MIGRATIONS,
                },
            ),
        )
        return self.get(anchor_id)

    def recover(
        self,
        *,
        cell_id: str,
        profile_alias: str,
        entry_path: Path,
        package_root: Path,
        channel_entry: str,
        launch_argv_template: Sequence[str],
        workspace_uuid: str,
        surface_uuid: str,
        session_id: str,
        stale_session_is_live: bool,
        prompt_pattern: str | None = None,
    ) -> ChannelTrustAnchor:
        """Replace a cell's ACTIVE anchor that names a session which is
        no longer the cell's live session, atomically and without any
        raw database edit (INFRA-261 requirement 3).

        This is the supported recovery path for the case
        :meth:`rebind` cannot cover: an operator-driven re-adoption of
        the exact failed cell/session where the seat binding that
        would authorize a rotation's profile/identity carry-forward no
        longer exists (the daemon already closed it). The caller is
        therefore trusted for identity fields exactly as :meth:`capture`
        trusts them (``profile_alias``, the four identity UUID-shaped
        fields, ``launch_argv_template``, and ``prompt_pattern``); the
        one thing this method itself must prove, from durable evidence
        the caller supplies as ``stale_session_is_live``, is that the
        anchor being replaced does not still name a genuinely live
        session -- retiring a live session's anchor out from under it
        would silently strand a running seat with no trust at all.

        Inputs otherwise mirror :meth:`capture`: every content fact
        (owner uid, entry sha256, dist-tree sha256, manifest name/
        version) is re-measured from disk here, never trusted from the
        caller. Unlike :meth:`capture`, that fresh measurement is then
        compared against the STALE anchor's own recorded content --
        exactly the "content drift" check :meth:`_rebind_in` and
        :meth:`adopt` already perform against their own predecessor --
        because a recovery is a bookkeeping fix for an unchanged build,
        never a vehicle for silently blessing a different one; any
        difference refuses with zero database mutation, exactly as a
        genuinely new build must go through :meth:`capture` (after an
        explicit :meth:`retire`) instead.

        Refusals, all with zero database mutation:

        * no active anchor for ``cell_id`` at all -- there is nothing
          to recover;
        * ``anchor_already_current`` -- the active anchor already names
          ``session_id``; recovering onto the same session is not a
          new decision, so repeating this call after a successful
          recovery is a safe, inert no-op-shaped refusal (idempotent);
        * ``stale_session_is_live`` is ``True`` -- the caller's own
          durable evidence says the session the active anchor names is
          still live, so replacing its anchor is refused outright;
        * the re-measured content does not match the stale anchor's
          recorded content -- a new trust decision, not a recovery.

        On success, in ONE transaction: the stale anchor is retired
        (``channel_trust_anchor.retired``, reason ``"recovered"``) and
        the successor is captured active (``channel_trust_anchor.
        captured``, payload carrying ``recovered_from`` naming the
        retired anchor's id) -- the same live double-check
        :meth:`_rebind_in` and :meth:`adopt` use guards against a
        concurrent change to the stale anchor between the read above
        and this transaction.
        """

        if canonical_channel_entry(channel_entry) is None:
            raise TrustRefused(
                f"channel_entry must be one of {CHANNEL_ENTRIES!r}"
            )
        if prompt_pattern is not None:
            _validate_prompt_pattern(prompt_pattern)
        canonical_session = str(uuid.UUID(str(session_id)))
        entry_path = Path(entry_path)
        package_root = Path(package_root)
        if not entry_path.is_absolute():
            raise TrustRefused("entry_path must be absolute")
        _require_no_symlinks(entry_path, package_root)

        stale = self.active_for_cell(cell_id)
        if stale is None:
            raise TrustRefused(
                f"cell {cell_id!r} has no active channel trust anchor to "
                "recover"
            )
        if stale.session_id == canonical_session:
            raise TrustRefused(
                "anchor_already_current: the active anchor "
                f"{stale.anchor_id!r} already names session "
                f"{canonical_session!r}; there is nothing to recover"
            )
        if stale_session_is_live:
            raise TrustRefused(
                "stale_session_is_live: the active anchor "
                f"{stale.anchor_id!r}'s session {stale.session_id!r} is "
                "still live (an active channel registration or cmux "
                "surface binding names it); refusing to replace a live "
                "session's trust anchor"
            )

        stat = entry_path.stat()
        entry_owner_uid = int(stat.st_uid)
        entry_sha256 = hashlib.sha256(entry_path.read_bytes()).hexdigest()
        dist_tree_sha256 = _dist_tree_sha256(package_root)
        manifest_name, manifest_version = _read_manifest(package_root)
        build_mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()

        if (
            entry_sha256 != stale.entry_sha256
            or dist_tree_sha256 != stale.dist_tree_sha256
            or manifest_name != stale.manifest_name
            or manifest_version != stale.manifest_version
            or entry_owner_uid != stale.entry_owner_uid
        ):
            raise TrustRefused(
                "the content re-measured for the recovering session does "
                f"not match the stale anchor {stale.anchor_id!r}'s "
                "recorded content; this is a new trust decision, not a "
                "recovery"
            )

        argv_template = tuple(str(token) for token in launch_argv_template)
        anchor_id = self._ids()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # The same live double-check pattern capture()/rebind()/
            # adopt() use: a concurrent retire or rebind of this exact
            # stale anchor between the read above and this transaction
            # fails closed rather than silently retiring the wrong row.
            live = connection.execute(
                "SELECT anchor_id FROM channel_trust_anchors "
                "WHERE cell_id = ? AND state = 'active'",
                (cell_id,),
            ).fetchone()
            if live is None or str(live["anchor_id"]) != stale.anchor_id:
                raise TrustRefused(
                    f"cell {cell_id!r}'s active anchor changed "
                    "concurrently; refusing to recover"
                )
            cursor = connection.execute(
                "UPDATE channel_trust_anchors SET state = 'retired', "
                "retired_at = ? WHERE anchor_id = ? AND state = 'active'",
                (stamp, stale.anchor_id),
            )
            if cursor.rowcount != 1:
                raise TrustRefused(
                    f"anchor {stale.anchor_id!r} is not retireable"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="channel_trust_anchor.retired",
                    aggregate_type="channel_trust_anchor",
                    aggregate_id=stale.anchor_id,
                    payload={"reason": "recovered"},
                ),
            )
            self._insert_captured_anchor(
                connection,
                anchor_id=anchor_id,
                cell_id=cell_id,
                profile_alias=profile_alias,
                entry_path=entry_path,
                entry_owner_uid=entry_owner_uid,
                entry_sha256=entry_sha256,
                dist_tree_sha256=dist_tree_sha256,
                manifest_name=manifest_name,
                manifest_version=manifest_version,
                channel_entry=channel_entry,
                build_mtime=build_mtime,
                launch_argv_template=argv_template,
                workspace_uuid=workspace_uuid,
                surface_uuid=surface_uuid,
                session_id=canonical_session,
                prompt_pattern=prompt_pattern,
                stamp=stamp,
                extra_event_payload={"recovered_from": stale.anchor_id},
            )
        return self.get(anchor_id)

    def adopt(
        self,
        *,
        source_cell_id: str,
        cell_id: str,
        profile_alias: str,
        entry_path: Path,
        package_root: Path,
        channel_entry: str,
        launch_argv_template: Sequence[str],
        workspace_uuid: str,
        surface_uuid: str,
        session_id: str,
        wrapper_settings_retired: bool = False,
    ) -> ChannelTrustAnchor:
        """Carry an already-proven anchor onto a SECOND cell that has no
        anchor of its own (INFRA-198 blocker 1).

        What the operator's one manual trust event proved is a PROGRAM
        identity — canonical entry path, entry owner uid, entry sha256,
        dist-tree sha256, manifest name/version, the fixed channel
        entry, and the launch argv template. None of those are
        properties of a cell, so a second visible lane may run under the
        same proof. The cell is Harness's own lane bookkeeping, and
        binding trust to it is what otherwise leaves every new cell
        permanently untrusted with no path to acquire an anchor —
        :meth:`capture` records a MANUAL trust event, and auto-capturing
        one would forge an operator decision that never happened.

        The safety argument is :meth:`rebind`'s, verbatim: the
        predecessor must be ``active`` AND carry bound prompt evidence
        (``prompt_pattern is None`` refuses — there is nothing fully
        proven to carry); every CONTENT fact is re-measured from disk
        here (symlink guard, owner uid, entry sha256, dist-tree sha256,
        manifest name/version, ``channel_entry``) and must equal the
        predecessor's exactly; the new seat's ``launch_argv_template``
        must match the predecessor's trusted template token for token
        except at the gate's bounded session substitutions or a
        managed prompt in a new immutable runtime; and
        ``profile_alias`` must equal the predecessor's or be
        provably Harness's own durable selection for this exact seat via
        :meth:`_selected_replacement`. Any difference is a genuinely new
        trust decision, refused with zero database mutation so the
        caller's manual-dialog fallback is the only path forward. The
        successor persists the PREDECESSOR's argv template verbatim, so
        the trusted launch baseline never drifts.

        The ONE deliberate difference from :meth:`rebind`: the
        predecessor is NOT retired. Adoption COPIES proven material to a
        second cell rather than rotating a single seat, so the source
        cell keeps its trust. The target cell must therefore have no
        active anchor of its own — an existing one is a different trust
        decision and refuses, exactly as :meth:`capture`'s at-most-one-
        active-per-cell rule requires.

        INFRA-187 (reopened): ``source_cell_id`` may belong to a
        DIFFERENT project than ``cell_id`` — a brand-new project's first
        cell has no same-project sibling to adopt from, and
        :meth:`proven_source_cell` widens to a cross-project candidate
        only in that case. Nothing above changes for that case: every
        program-identity fact is still re-measured from disk and
        compared to the predecessor's exactly, so a proven anchor from
        another project is accepted only when the build it proves is
        genuinely unchanged. The adopted anchor's event payload records
        the source cell's project (``source_project_key``) alongside
        ``source_cell_id`` purely for audit trail; it is never compared
        against anything.
        """

        if canonical_channel_entry(channel_entry) is None:
            raise TrustRefused(
                f"channel_entry must be one of {CHANNEL_ENTRIES!r}"
            )
        canonical_session = str(uuid.UUID(str(session_id)))
        entry_path = Path(entry_path)
        package_root = Path(package_root)
        if not entry_path.is_absolute():
            raise TrustRefused("entry_path must be absolute")
        _require_no_symlinks(entry_path, package_root)

        if self.active_for_cell(cell_id) is not None:
            raise TrustRefused(
                f"cell {cell_id!r} already has an active channel trust "
                "anchor; retire it first"
            )
        predecessor = self.active_for_cell(source_cell_id)
        if predecessor is None:
            raise TrustRefused(
                f"cell {source_cell_id!r} has no active channel trust anchor "
                "to adopt"
            )
        if predecessor.prompt_pattern is None:
            raise TrustRefused(
                f"anchor {predecessor.anchor_id!r} has no bound "
                "prompt_pattern; trust is not yet fully proven and cannot "
                "be carried forward"
            )

        # Identical to rebind: profile and launch composition are never
        # adopted from caller input. The adopting seat's argv must equal
        # the trusted template token for token except at the existing
        # bounded identity and immutable-runtime prompt slots
        # — otherwise drift would become the trusted baseline the gate
        # compares against. A different profile is honored only as
        # Harness's own durable selection for this exact seat.
        selected_binding_id: str | None = None
        selected_intent_id: str | None = None
        if profile_alias != predecessor.profile_alias:
            selected_binding_id, selected_intent_id = self._selected_replacement(
                cell_id,
                session_id=canonical_session,
                profile_alias=profile_alias,
                workspace_uuid=workspace_uuid,
                surface_uuid=surface_uuid,
            )
        adopting_argv = tuple(str(token) for token in launch_argv_template)
        match = argv_template_match(
            adopting_argv,
            predecessor.launch_argv_template,
            session_id=canonical_session,
            wrapper_settings_retired=wrapper_settings_retired,
            allow_binary_migration=True,
        )
        if match is None:
            raise TrustRefused(
                "the adopting launch argv does not match the proven "
                f"anchor {predecessor.anchor_id!r}'s trusted launch "
                "template (only session identity, the managed prompt's "
                "immutable runtime generation, the role-package hash or the "
                "--model value may differ); this is a "
                "new trust decision, not an adoption of proven trust"
            )

        stat = entry_path.stat()
        entry_owner_uid = int(stat.st_uid)
        entry_sha256 = hashlib.sha256(entry_path.read_bytes()).hexdigest()
        dist_tree_sha256 = _dist_tree_sha256(package_root)
        manifest_name, manifest_version = _read_manifest(package_root)
        build_mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()

        if (
            entry_sha256 != predecessor.entry_sha256
            or dist_tree_sha256 != predecessor.dist_tree_sha256
            or manifest_name != predecessor.manifest_name
            or manifest_version != predecessor.manifest_version
            or entry_owner_uid != predecessor.entry_owner_uid
            or not same_channel_entry(channel_entry, predecessor.channel_entry)
        ):
            raise TrustRefused(
                "the content re-measured at the adopting entry path does "
                f"not match the proven anchor {predecessor.anchor_id!r}; "
                "this is a new trust decision, not an adoption of proven "
                "trust"
            )

        anchor_id = self._ids()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # The same live double-check pattern capture() and rebind()
            # use: a concurrent retire or rebind of this exact
            # predecessor, or a concurrent capture/adopt for the target
            # cell, between the reads above and this transaction fails
            # closed rather than copying trust that just moved.
            live_source = connection.execute(
                "SELECT anchor_id FROM channel_trust_anchors "
                "WHERE cell_id = ? AND state = 'active'",
                (source_cell_id,),
            ).fetchone()
            if (
                live_source is None
                or str(live_source["anchor_id"]) != predecessor.anchor_id
            ):
                raise TrustRefused(
                    f"cell {source_cell_id!r}'s active anchor changed "
                    "concurrently; refusing to adopt"
                )
            live_target = connection.execute(
                "SELECT anchor_id FROM channel_trust_anchors "
                "WHERE cell_id = ? AND state = 'active'",
                (cell_id,),
            ).fetchone()
            if live_target is not None:
                raise TrustRefused(
                    f"cell {cell_id!r} already has an active channel trust "
                    "anchor; retire it first"
                )
            # Audit trail only (INFRA-187 reopened): which project the
            # source cell belongs to, so a cross-project adoption is
            # visible in the event log. Never compared against anything.
            source_project_row = connection.execute(
                "SELECT project_key FROM project_cells WHERE cell_id = ?",
                (source_cell_id,),
            ).fetchone()
            source_project_key = (
                None
                if source_project_row is None
                else str(source_project_row["project_key"])
            )
            connection.execute(
                "INSERT INTO channel_trust_anchors("
                "anchor_id, cell_id, profile_alias, canonical_entry_path, "
                "entry_owner_uid, entry_sha256, dist_tree_sha256, "
                "manifest_name, manifest_version, channel_entry, "
                "build_mtime, launch_argv_template_json, workspace_uuid, "
                "surface_uuid, session_id, prompt_pattern, state, "
                "created_at, retired_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "'active', ?, NULL)",
                (
                    anchor_id,
                    cell_id,
                    profile_alias,
                    str(entry_path),
                    entry_owner_uid,
                    entry_sha256,
                    dist_tree_sha256,
                    manifest_name,
                    manifest_version,
                    channel_entry,
                    build_mtime,
                    json.dumps(
                        list(
                            migrated_template(
                                match,
                                adopting_argv,
                                predecessor.launch_argv_template,
                            )
                        ),
                        sort_keys=True,
                    ),
                    workspace_uuid,
                    surface_uuid,
                    canonical_session,
                    predecessor.prompt_pattern,
                    stamp,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="channel_trust_anchor.adopted",
                    aggregate_type="channel_trust_anchor",
                    aggregate_id=anchor_id,
                    payload={
                        "cell_id": cell_id,
                        "source_cell_id": source_cell_id,
                        "source_project_key": source_project_key,
                        "profile_alias": profile_alias,
                        "canonical_entry_path": str(entry_path),
                        "session_id": canonical_session,
                        "predecessor_anchor_id": predecessor.anchor_id,
                        "predecessor_profile_alias": predecessor.profile_alias,
                        "selected_binding_id": selected_binding_id,
                        "selected_intent_id": selected_intent_id,
                        "launch_template_match": match,
                        "template_migrated": match in TEMPLATE_MIGRATIONS,
                    },
                ),
            )
        return self.get(anchor_id)

    def _selected_replacement(
        self,
        cell_id: str,
        *,
        session_id: str,
        profile_alias: str,
        workspace_uuid: str,
        surface_uuid: str,
    ) -> tuple[str, str]:
        """Prove ``profile_alias`` is Harness's durable replacement
        selection for exactly this seat (Sol correction 531484d2).

        Two Harness-owned rows must agree, neither of which the caller
        supplies: the cell's single active lead binding (the seat
        boundary) naming exactly this session, profile, workspace, and
        surface, and the bound write-ahead activation intent that
        produced it (the selection committed before any external
        create) naming the same session and profile. Returns their ids
        as rebind evidence; any absence or disagreement refuses.
        """

        refusal = (
            f"profile_alias {profile_alias!r} differs from the retiring "
            "anchor's trusted profile and is not the Harness-selected "
            f"replacement binding for cell {cell_id!r}"
        )
        binding = lead_seat_row(self._database, cell_id, session_id)
        if binding is None:
            raise TrustRefused(f"{refusal}: no active or staged lead seat binding")
        if (
            _canonical_uuid(binding["session_id"]) != session_id
            or str(binding["profile_alias"]) != profile_alias
            or str(binding["workspace_uuid"]) != workspace_uuid
            or str(binding["surface_uuid"]) != surface_uuid
        ):
            raise TrustRefused(
                f"{refusal}: the active lead seat binding names a different "
                "session, profile, workspace, or surface"
            )
        binding_id = str(binding["binding_id"])
        intent = self._database.execute(
            "SELECT intent_id, session_id, profile_alias "
            "FROM cmux_activation_intents "
            "WHERE state = 'bound' AND binding_id = ? AND cell_id = ?",
            (binding_id, cell_id),
        ).fetchone()
        if intent is None:
            raise TrustRefused(
                f"{refusal}: the seat binding has no bound activation intent"
            )
        if (
            _canonical_uuid(intent["session_id"]) != session_id
            or str(intent["profile_alias"]) != profile_alias
        ):
            raise TrustRefused(
                f"{refusal}: the bound activation intent selected a different "
                "session or profile"
            )
        return binding_id, str(intent["intent_id"])

    def retire(self, anchor_id: str) -> ChannelTrustAnchor:
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            self._retire_in(connection, anchor_id, stamp=stamp)
        return self.get(anchor_id)

    def _retire_in(
        self, connection: sqlite3.Connection, anchor_id: str, *, stamp: str
    ) -> None:
        cursor = connection.execute(
            "UPDATE channel_trust_anchors SET state = 'retired', "
            "retired_at = ? WHERE anchor_id = ? AND state = 'active'",
            (stamp, anchor_id),
        )
        if cursor.rowcount != 1:
            raise TrustRefused(f"anchor {anchor_id!r} is not retireable")
        self._events.append(
            connection,
            EventInput(
                event_type="channel_trust_anchor.retired",
                aggregate_type="channel_trust_anchor",
                aggregate_id=anchor_id,
                payload={},
            ),
        )

    def complete_prompt(
        self, anchor_id: str, prompt_pattern: str
    ) -> ChannelTrustAnchor:
        """Bind the confirmation prompt shape to an anchor, exactly once.

        Refuses if the anchor is not active, already carries a bound
        (non-NULL) ``prompt_pattern``, or the pattern is empty or an
        invalid regular expression. The row is left completely
        untouched in every refusal case.
        """

        _validate_prompt_pattern(prompt_pattern)
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT prompt_pattern FROM channel_trust_anchors "
                "WHERE anchor_id = ? AND state = 'active'",
                (anchor_id,),
            ).fetchone()
            if row is None:
                raise TrustRefused(f"anchor {anchor_id!r} is not active")
            if row["prompt_pattern"] is not None:
                raise TrustRefused(
                    f"anchor {anchor_id!r} already has a bound prompt_pattern"
                )
            cursor = connection.execute(
                "UPDATE channel_trust_anchors SET prompt_pattern = ? "
                "WHERE anchor_id = ? AND state = 'active' "
                "AND prompt_pattern IS NULL",
                (prompt_pattern, anchor_id),
            )
            if cursor.rowcount != 1:
                raise TrustRefused(
                    f"anchor {anchor_id!r} prompt_pattern could not be bound"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="channel_trust_anchor.prompt_completed",
                    aggregate_type="channel_trust_anchor",
                    aggregate_id=anchor_id,
                    payload={"anchor_id": anchor_id},
                ),
            )
        return self.get(anchor_id)

    def capture_after_confirmation(
        self,
        *,
        cell_id: str,
        session_id: str,
        workspace_uuid: str,
        surface_uuid: str,
        profile_alias: str,
    ) -> ChannelTrustAnchor | None:
        """Persist the anchor the operator's one manual Enter proved.

        INFRA-187 (2026-09-03, cell 9e7e5c87): after an ``anchor_present``
        refusal the operator confirmed the dialog by hand, the exact
        bound ``harness-control`` process registered, and nothing
        captured an anchor -- so no active cell held a proven anchor and
        no new project could ever adopt one. Called by the channel hub
        on the FIRST registration of a session: the newest live refusal
        for this cell must be stashed for exactly this session, its
        dialog text must be the approved structure the operator-driven
        CLI capture requires, and the build must measure identical to
        the refusal-time digests -- otherwise ``None`` with no write.
        Success reuses :meth:`capture` (the manual-trust-event recorder)
        with the approved prompt pattern and marks the refusal receipt
        superseded so a re-registration never captures twice.

        INFRA-263: a managed rotation's replacement seat can instead
        leave behind a ``canonical_path`` (or other bound-field)
        refusal against the RETIRED session's still-active anchor —
        real content drift, correctly failed closed — whose stashed
        evidence carries ``stale_anchor_id`` rather than
        ``first_failure == "anchor_present"``. That refusal is chosen
        here exactly the same way, and its replacement is captured by
        :meth:`_capture_replacement_after_confirmation`, which retires
        the stale anchor and inserts the successor atomically so the
        retired session's anchor can never authorize the replacement
        seat and is retired only once the new exact anchor is proven.
        """

        canonical_session = _canonical_uuid(session_id)
        if canonical_session is None:
            return None
        rows = self._database.execute(
            "SELECT operation_id, result_json FROM control_operations "
            "WHERE cell_id = ? AND kind = 'channel.approval_required' "
            "AND state != 'superseded' ORDER BY created_at DESC, rowid DESC",
            (cell_id,),
        ).fetchall()
        chosen: tuple[str, dict[str, Any]] | None = None
        for row in rows:
            try:
                result = json.loads(str(row["result_json"]))
            except json.JSONDecodeError:
                continue
            if (
                isinstance(result, dict)
                and _canonical_uuid(result.get("session_id")) == canonical_session
                and (
                    result.get("first_failure") == "anchor_present"
                    or result.get("stale_anchor_id") is not None
                )
            ):
                chosen = (str(row["operation_id"]), result)
                break
        if chosen is None:
            return None
        operation_id, evidence = chosen
        stale_anchor_id = evidence.get("stale_anchor_id")
        screen = evidence.get("screen")
        argv = evidence.get("launch_argv")
        if (
            not isinstance(screen, str)
            or not isinstance(argv, list)
            # INFRA-394 (critique F3): the three fixed markers literally,
            # the entry under either spelling -- exactly as the CLI
            # capture twin does -- so a legacy-dialog seat is captured.
            or any(
                marker not in screen
                for marker in APPROVED_PROMPT_MARKERS
                if marker != CHANNEL_ENTRY
            )
            or not any(entry in screen for entry in CHANNEL_ENTRIES)
            or not displayed_channel_entries_valid(screen)
        ):
            return None
        try:
            entry_path = Path(str(evidence["entry_path"]))
            package_root = Path(str(evidence["package_root"]))
            measured_entry = hashlib.sha256(entry_path.read_bytes()).hexdigest()
            measured_tree = _dist_tree_sha256(package_root)
        except (KeyError, OSError, ValueError):
            return None
        if measured_entry != evidence.get(
            "entry_sha256"
        ) or measured_tree != evidence.get("dist_tree_sha256"):
            return None
        if isinstance(stale_anchor_id, str) and stale_anchor_id:
            return self._capture_replacement_after_confirmation(
                cell_id=cell_id,
                session_id=canonical_session,
                workspace_uuid=workspace_uuid,
                surface_uuid=surface_uuid,
                profile_alias=profile_alias,
                stale_anchor_id=stale_anchor_id,
                entry_path=entry_path,
                package_root=package_root,
                launch_argv=argv,
                measured_entry_sha256=measured_entry,
                measured_dist_tree_sha256=measured_tree,
                operation_id=operation_id,
            )
        try:
            anchor = self.capture(
                cell_id=cell_id,
                profile_alias=profile_alias,
                entry_path=entry_path,
                package_root=package_root,
                channel_entry=CHANNEL_ENTRY,
                launch_argv_template=tuple(str(token) for token in argv),
                workspace_uuid=workspace_uuid,
                surface_uuid=surface_uuid,
                session_id=canonical_session,
                prompt_pattern=APPROVED_PROMPT_PATTERN,
            )
        except Exception:
            return None
        with suppress(Exception), self._database.transaction() as connection:
            connection.execute(
                "UPDATE control_operations SET state = 'superseded', "
                "updated_at = ? WHERE operation_id = ? AND state != 'superseded'",
                (datetime.now(UTC).isoformat(), operation_id),
            )
        return anchor

    def _confirmation_predecessor_is_live(
        self, reader: Any, *, cell_id: str, incumbent: str, replacement: str
    ) -> bool:
        """A permitted staged handoff keeps its incumbent binding until trust.

        Ignore only that exact binding, never another cell's binding or a
        registered incumbent. Re-evaluate on the capture write connection.
        """
        if (
            reader.execute(
                "SELECT 1 FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (incumbent,),
            ).fetchone()
            is not None
        ):
            return True
        seat = lead_seat_row(reader, cell_id, replacement)
        staged = seat is not None and seat["state"] == "residual"
        permit = None
        if staged:
            permit = reader.execute(
                "SELECT p.* FROM handoff_execution_permits p JOIN handoffs h "
                "ON h.handoff_id = p.handoff_id "
                "WHERE p.cell_id = ? AND p.incumbent_session_id = ? "
                "AND p.replacement_session_id = ? AND p.state = 'active' "
                "AND p.expires_at > ? AND h.state = 'acknowledged' "
                "AND h.cell_id = p.cell_id "
                "AND h.replacement_session_id = p.replacement_session_id "
                "AND p.replacement_profile_alias = ? "
                "AND h.rowid = (SELECT max(rowid) FROM handoffs "
                "WHERE cell_id = p.cell_id AND state = 'acknowledged')",
                (
                    cell_id,
                    incumbent,
                    replacement,
                    datetime.now(UTC).isoformat(),
                    seat["profile_alias"],
                ),
            ).fetchone()
        if permit is not None:
            from hermes_orchestrator.handoff_permits import (
                PermitRefused,
                _row_to_permit,
                prove_permit_in,
            )
            try:
                prove_permit_in(reader, _row_to_permit(permit))
            except PermitRefused:
                permit = None
        return (
            reader.execute(
                "SELECT 1 FROM cmux_surface_bindings "
                "WHERE session_id = ? AND state = 'active' "
                "AND NOT (cell_id = ? AND role = 'lead' AND ?)",
                (incumbent, cell_id, permit is not None),
            ).fetchone()
            is not None
        )

    def _capture_replacement_after_confirmation(
        self,
        *,
        cell_id: str,
        session_id: str,
        workspace_uuid: str,
        surface_uuid: str,
        profile_alias: str,
        stale_anchor_id: str,
        entry_path: Path,
        package_root: Path,
        launch_argv: Sequence[object],
        measured_entry_sha256: str,
        measured_dist_tree_sha256: str,
        operation_id: str,
    ) -> ChannelTrustAnchor | None:
        """INFRA-263: the visible-confirmation replacement path.

        Called only from :meth:`capture_after_confirmation` once its
        shared checks (screen markers, ``displayed_channel_entries_
        valid``, and the re-measured content matching the refusal-time
        digests) already passed against a receipt that named
        ``stale_anchor_id``. Everything here is an ADDITIONAL,
        narrower proof that this is genuinely the confirmed rotation
        replacement and not a stale or reused receipt:

        * the cell's CURRENT active anchor must still be exactly
          ``stale_anchor_id``, and it must still name a session other
          than the one registering now (requirement 3: the retired
          session's anchor is retired only when the new exact anchor
          is proven, never speculatively);
        * the stale anchor's own session must not be live -- no active
          ``channel_registrations`` row and no active
          ``cmux_surface_bindings`` row names it (the same evidence-only
          liveness predicate the CLI's ``recover`` handler uses);
        * ``workspace_uuid``/``surface_uuid`` must be the cell's own
          active lead binding -- always true on the hub's call, checked
          again here so this method never trusts a caller's say-so.

        On success, in ONE ``BEGIN IMMEDIATE`` transaction (with a live
        re-check that the active anchor is still ``stale_anchor_id``,
        exactly as :meth:`_rebind_in`/:meth:`recover` guard their own
        predecessor): the stale anchor is retired
        (``channel_trust_anchor.retired``, reason
        ``"replaced_after_confirmation"``), the successor is inserted
        active and pinned to this exact (session, cell, workspace,
        surface) with ``prompt_pattern = APPROVED_PROMPT_PATTERN``, and
        the confirmation receipt is marked superseded -- so a
        re-registration of the same session finds no live receipt and
        captures nothing a second time. Any failure anywhere in this
        method -- including one injected between the retire and the
        insert -- returns ``None`` with the transaction rolled back:
        the stale anchor is left active and no successor row exists.
        """

        stale = self.active_for_cell(cell_id)
        if (
            stale is None
            or stale.anchor_id != stale_anchor_id
            or stale.session_id == session_id
        ):
            return None
        if self._confirmation_predecessor_is_live(
            self._database,
            cell_id=cell_id,
            incumbent=stale.session_id,
            replacement=session_id,
        ):
            return None
        lead_binding = lead_seat_row(self._database, cell_id, session_id)
        if (
            lead_binding is None
            or _canonical_uuid(lead_binding["session_id"]) != session_id
            or str(lead_binding["workspace_uuid"]) != workspace_uuid
            or str(lead_binding["surface_uuid"]) != surface_uuid
        ):
            return None

        try:
            _require_no_symlinks(entry_path, package_root)
            stat = entry_path.stat()
            entry_owner_uid = int(stat.st_uid)
            manifest_name, manifest_version = _read_manifest(package_root)
            build_mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()
        except (TrustRefused, OSError, ValueError):
            return None

        content_changed = (
            measured_entry_sha256 != stale.entry_sha256
            or measured_dist_tree_sha256 != stale.dist_tree_sha256
            or manifest_name != stale.manifest_name
            or manifest_version != stale.manifest_version
            or entry_owner_uid != stale.entry_owner_uid
        )

        anchor_id = self._ids()
        stamp = self._now().isoformat()
        try:
            with self._database.transaction() as connection:
                live = connection.execute(
                    "SELECT anchor_id FROM channel_trust_anchors "
                    "WHERE cell_id = ? AND state = 'active'",
                    (cell_id,),
                ).fetchone()
                if live is None or str(live["anchor_id"]) != stale.anchor_id:
                    raise TrustRefused(
                        f"cell {cell_id!r}'s active anchor changed "
                        "concurrently; refusing to capture the replacement"
                    )
                # Sol correction 563af6dc (Important): the checks above
                # the transaction are only cheap early exits. The proof
                # that authorizes retiring the stale anchor is re-run
                # HERE, on this BEGIN IMMEDIATE connection, immediately
                # before the retirement -- a registration or binding
                # for the stale session that landed between the outer
                # reads and transaction entry, or a change of the cell's
                # active lead binding away from the exact caller-
                # supplied seat, refuses and rolls the whole transaction
                # back with zero writes.
                if self._confirmation_predecessor_is_live(
                    connection,
                    cell_id=cell_id,
                    incumbent=stale.session_id,
                    replacement=session_id,
                ):
                    raise TrustRefused(
                        f"stale session {stale.session_id!r} became live "
                        "concurrently; refusing to retire its anchor"
                    )
                locked_lead = lead_seat_row(connection, cell_id, session_id)
                if (
                    locked_lead is None
                    or _canonical_uuid(locked_lead["session_id"]) != session_id
                    or str(locked_lead["workspace_uuid"]) != workspace_uuid
                    or str(locked_lead["surface_uuid"]) != surface_uuid
                ):
                    raise TrustRefused(
                        f"cell {cell_id!r}'s active lead binding changed "
                        "concurrently; refusing to capture the replacement "
                        "for a seat that is no longer active"
                    )
                cursor = connection.execute(
                    "UPDATE channel_trust_anchors SET state = 'retired', "
                    "retired_at = ? WHERE anchor_id = ? AND state = 'active'",
                    (stamp, stale.anchor_id),
                )
                if cursor.rowcount != 1:
                    raise TrustRefused(f"anchor {stale.anchor_id!r} is not retireable")
                self._events.append(
                    connection,
                    EventInput(
                        event_type="channel_trust_anchor.retired",
                        aggregate_type="channel_trust_anchor",
                        aggregate_id=stale.anchor_id,
                        payload={
                            "reason": "replaced_after_confirmation",
                            "replaced_by_session": session_id,
                        },
                    ),
                )
                self._insert_captured_anchor(
                    connection,
                    anchor_id=anchor_id,
                    cell_id=cell_id,
                    profile_alias=profile_alias,
                    entry_path=entry_path,
                    entry_owner_uid=entry_owner_uid,
                    entry_sha256=measured_entry_sha256,
                    dist_tree_sha256=measured_dist_tree_sha256,
                    manifest_name=manifest_name,
                    manifest_version=manifest_version,
                    channel_entry=CHANNEL_ENTRY,
                    build_mtime=build_mtime,
                    launch_argv_template=[str(token) for token in launch_argv],
                    workspace_uuid=workspace_uuid,
                    surface_uuid=surface_uuid,
                    session_id=session_id,
                    prompt_pattern=APPROVED_PROMPT_PATTERN,
                    stamp=stamp,
                    extra_event_payload={
                        "recovered_from": stale.anchor_id,
                        "content_changed": content_changed,
                        "confirmation_receipt_id": operation_id,
                    },
                )
                connection.execute(
                    "UPDATE control_operations SET state = 'superseded', "
                    "updated_at = ? WHERE operation_id = ? "
                    "AND state != 'superseded'",
                    (datetime.now(UTC).isoformat(), operation_id),
                )
        except Exception:
            return None
        return self.get(anchor_id)

    def active_for_cell(self, cell_id: str) -> ChannelTrustAnchor | None:
        row = self._database.execute(
            "SELECT * FROM channel_trust_anchors "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        return None if row is None else _row_to_anchor(row)

    def proven_source_cell(
        self, project_key: str, *, exclude_cell_id: str
    ) -> str | None:
        """A sibling cell whose anchor is fully proven, or ``None``.

        The source for :meth:`adopt` (INFRA-198 blocker 1). Anchors
        carry no project of their own, so the project comes from the
        cell that holds them. Only a fully proven anchor qualifies —
        ``active`` with bound prompt evidence — which is the same bar
        :meth:`adopt` re-checks; selecting a candidate here decides
        nothing on its own, since every content fact is re-measured and
        re-compared there before anything is written.

        A live holding cell is preferred, but the trust decision does
        not die with the process that displayed it. If no live cell has
        a matching proven anchor, a failed cell's still-active anchor is
        a valid fallback; :meth:`adopt` re-measures the build and launch
        facts before copying it. Among otherwise equal candidates, a
        ``development`` lane cell is preferred over a ``harness`` one:
        the development lane is where the operator's one manual trust
        decision is actually made, so its anchor is the closest thing
        to the original proof.

        Within that preference the newest qualifying anchor wins,
        deterministically. Several proven anchors in one project are
        equally valid proofs of the same program identity, and any that
        no longer matches the live entry is refused by the
        re-measurement rather than trusted.

        INFRA-187 (reopened): a same-project sibling is always tried
        FIRST, exactly as above and with the same ordering. Only when
        ``project_key`` has no qualifying sibling of its own does the
        search widen to a proven, actively-held anchor belonging to
        ANOTHER project — same live-cell preference, same
        development-over-harness preference, same newest-wins tiebreak,
        just without the ``project_key`` filter. This is safe to widen
        SOLELY because selecting a candidate here still decides nothing:
        :meth:`adopt` unconditionally re-measures and compares every
        program-identity fact (canonical entry path, owner uid, entry
        sha256, dist-tree sha256, manifest name/version, the fixed
        channel entry, and the launch argv template modulo its two
        permitted substitution slots) against whatever candidate is
        returned here, and refuses with zero database writes on any
        difference. An unchanged build is the same operator-proven
        PROGRAM identity regardless of which project's cell happens to
        hold the anchor that proves it — a brand-new project's first
        cell would otherwise have no possible source, ever, since it can
        by definition have no siblings in its own project yet.
        """

        candidates = self.proven_source_cells(
            project_key, exclude_cell_id=exclude_cell_id
        )
        return None if not candidates else candidates[0]

    def proven_source_cells(
        self, project_key: str, *, exclude_cell_id: str
    ) -> tuple[str, ...]:
        """All proven candidates, preferred project first.

        Selection alone cannot prove that a historical anchor still
        matches the current launch.  Callers may therefore try these in
        order and let :meth:`adopt` perform the authoritative comparison.
        """

        rows = self._database.execute(
            "SELECT anchors.cell_id AS cell_id FROM channel_trust_anchors "
            "AS anchors JOIN project_cells AS cells "
            "ON cells.cell_id = anchors.cell_id "
            "WHERE anchors.cell_id != ? AND anchors.state = 'active' "
            "AND anchors.prompt_pattern IS NOT NULL "
            "ORDER BY CASE WHEN cells.project_key = ? THEN 0 ELSE 1 END, "
            "CASE WHEN cells.state = 'active' THEN 0 ELSE 1 END, "
            "CASE WHEN cells.lane_role = 'development' THEN 0 ELSE 1 END, "
            "anchors.created_at DESC, anchors.rowid DESC",
            (exclude_cell_id, project_key),
        ).fetchall()
        return tuple(str(row["cell_id"]) for row in rows)

    def get(self, anchor_id: str) -> ChannelTrustAnchor:
        row = self._database.execute(
            "SELECT * FROM channel_trust_anchors WHERE anchor_id = ?",
            (anchor_id,),
        ).fetchone()
        if row is None:
            raise KeyError(anchor_id)
        return _row_to_anchor(row)


class _CheckFailed(Exception):
    """Internal signal naming the first failed verification check."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


class ChannelTrustGate:
    """Re-derive every bound field live and gate the auto-confirmation.

    ``read_screen`` and ``confirm`` are plain synchronous, zero-argument
    callables — the lead binds them to the exact validated cmux surface
    at wiring time (e.g. a partial application of a narrow
    ``read_screen(ref)`` / ``confirm_channel_dialog(ref)`` cmux op via
    ``asyncio.run`` or an existing loop bridge). This gate never chooses
    a target and never imports cmux.
    """

    def __init__(
        self,
        database: Database,
        events: EventStore,
        anchors: ChannelTrustAnchors,
        control: ControlOperations,
        read_screen: Callable[[], str],
        confirm: Callable[[], None],
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._anchors = anchors
        self._control = control
        self._read_screen = read_screen
        self._confirm = confirm
        self._now = now or (lambda: datetime.now(UTC))

    def evaluate(
        self,
        *,
        cell_id: str,
        session_id: str,
        workspace_uuid: str,
        surface_uuid: str,
        profile_alias: str,
        entry_path: Path,
        package_root: Path,
        launch_argv: list[str],
        screen_text: str | None = None,
    ) -> TrustVerdict:
        """Confirm only on a full live re-derivation match; fail closed
        on any mismatch, drift, ambiguity, or measurement exception.

        Checks run in a fixed order and stop at the first failure; that
        failure's name is the only thing carried in the refusal
        receipt. Every measurement failure is caught and turned into a
        refusal; only the anchor lookup may propagate an exception.

        The keypress itself is guarded by a durable at-most-once claim
        (``channel.confirm_claimed``): the claim must record BEFORE
        ``confirm`` is called — a live duplicate or a claim-record
        failure means zero keypresses. After the claim, and immediately
        before the Enter, the approved dialog is re-read and fully
        re-validated on the exact bound surface
        (:meth:`_final_boundary_failure`): a final-boundary anomaly
        sends no key and records a durable approval-required refusal
        while the retained claim keeps blocking blind retry. After the
        external action
        either the ``channel.auto_confirmed`` completion or an explicit
        ``channel.confirm_ambiguous`` state is recorded. A failed or
        uncertain keypress is never blindly retried: the live claim
        keeps refusing until an operator acknowledges it.
        """

        project_key = self._project_key_for(cell_id)
        anchor: ChannelTrustAnchor | None = None
        current_check = "anchor_present"
        try:
            anchor = self._anchors.active_for_cell(cell_id)
            if anchor is None:
                raise _CheckFailed(current_check)

            current_check = "canonical_path"
            entry_path = Path(entry_path)
            package_root = Path(package_root)
            _require_no_symlinks(entry_path, package_root)
            path_match = _sidecar_entry_path_match(
                entry_path, anchor.canonical_entry_path
            )
            if path_match is None:
                raise _CheckFailed(current_check)

            current_check = "owner_uid"
            if int(entry_path.stat().st_uid) != anchor.entry_owner_uid:
                raise _CheckFailed(current_check)

            current_check = "entry_sha256"
            entry_sha256 = hashlib.sha256(entry_path.read_bytes()).hexdigest()
            if entry_sha256 != anchor.entry_sha256:
                raise _CheckFailed(current_check)

            current_check = "dist_tree_sha256"
            dist_tree_sha256 = _dist_tree_sha256(package_root)
            if dist_tree_sha256 != anchor.dist_tree_sha256:
                raise _CheckFailed(current_check)

            current_check = "manifest"
            manifest_name, manifest_version = _read_manifest(package_root)
            if (manifest_name, manifest_version) != (
                anchor.manifest_name,
                anchor.manifest_version,
            ):
                raise _CheckFailed(current_check)

            current_check = "channel_entry_single"
            if not _channel_entry_appears_once(launch_argv):
                raise _CheckFailed(current_check)

            current_check = "argv_template_match"
            canonical_session = str(uuid.UUID(str(session_id)))
            if not _argv_matches_template(
                launch_argv,
                anchor.launch_argv_template,
                session_id=canonical_session,
            ):
                raise _CheckFailed(current_check)

            current_check = "workspace_uuid"
            if workspace_uuid != anchor.workspace_uuid:
                raise _CheckFailed(current_check)

            current_check = "surface_uuid"
            if surface_uuid != anchor.surface_uuid:
                raise _CheckFailed(current_check)

            current_check = "session_id"
            if canonical_session != anchor.session_id:
                raise _CheckFailed(current_check)

            current_check = "profile_alias"
            if profile_alias != anchor.profile_alias:
                raise _CheckFailed(current_check)

            current_check = "build_mtime"
            build_mtime = datetime.fromtimestamp(
                entry_path.stat().st_mtime, tz=UTC
            ).isoformat()
            # INFRA-579: a generation bump reaches here only with every
            # content check above matched; its rebuilt entry's new mtime
            # is expected (see ``_sidecar_entry_path_match``).
            if path_match == "exact" and build_mtime != anchor.build_mtime:
                raise _CheckFailed(current_check)

            current_check = "prompt_evidence_pending"
            if anchor.prompt_pattern is None:
                raise _CheckFailed(current_check)

            current_check = "prompt_matcher_fixed"
            # INFRA-394: the matcher is derived from the stored pattern
            # by the ONE canonicalisation, so an anchor captured under
            # either spelling of the channel entry reads a dialog
            # displaying either. A stored pattern that is not the
            # approved fixed matcher still yields ``None`` and still
            # fails closed here.
            prompt_matcher = compatible_prompt_matcher(anchor.prompt_pattern)
            if prompt_matcher is None:
                raise _CheckFailed(current_check)

            current_check = "prompt_match"
            text = self._read_screen() if screen_text is None else screen_text
            matches = list(re.finditer(prompt_matcher, text))
            if len(matches) != 1:
                raise _CheckFailed(current_check)
            prompt_match_sha256 = hashlib.sha256(
                matches[0].group(0).encode()
            ).hexdigest()
        except _CheckFailed as failed:
            evidence: dict[str, Any] | None = None
            if failed.name == "anchor_present":
                # INFRA-187 (2026-09-03): the one manual Enter that follows
                # this refusal is a real trust event; stash exactly what
                # ``capture_after_confirmation`` needs to persist it once
                # the exact session registers (paths, argv, dialog text,
                # and the build digests measured right now).
                evidence = {
                    "session_id": str(session_id),
                    "entry_path": str(entry_path),
                    "package_root": str(package_root),
                    "launch_argv": list(launch_argv),
                }
                if screen_text is not None:
                    evidence["screen"] = screen_text
                with suppress(Exception):
                    evidence["entry_sha256"] = hashlib.sha256(
                        Path(entry_path).read_bytes()
                    ).hexdigest()
                    evidence["dist_tree_sha256"] = _dist_tree_sha256(
                        Path(package_root)
                    )
            elif anchor is not None:
                # INFRA-263: a managed rotation's replacement seat can
                # face the RETIRED session's still-active anchor —
                # refusing on ``canonical_path`` (a generation bump) or
                # any other bound field, never ``anchor_present`` (an
                # anchor exists, it just does not name this session
                # any more). That refusal, once the operator confirms
                # the dialog visibly, is exactly as real a trust event
                # as ``anchor_present``'s — so the same evidence is
                # stashed here, plus the stale anchor's own id, whenever
                # the anchor being evaluated against names a DIFFERENT
                # session than the one being evaluated. A same-session
                # refusal (an ordinary build change, not a rotation)
                # stashes nothing extra, exactly as before.
                canonical_evaluated_session: str | None = None
                with suppress(Exception):
                    canonical_evaluated_session = str(uuid.UUID(str(session_id)))
                if (
                    canonical_evaluated_session is not None
                    and anchor.session_id != canonical_evaluated_session
                ):
                    evidence = {
                        "session_id": str(session_id),
                        "entry_path": str(entry_path),
                        "package_root": str(package_root),
                        "launch_argv": list(launch_argv),
                        "stale_anchor_id": anchor.anchor_id,
                    }
                    if screen_text is not None:
                        evidence["screen"] = screen_text
                    with suppress(Exception):
                        evidence["entry_sha256"] = hashlib.sha256(
                            Path(entry_path).read_bytes()
                        ).hexdigest()
                        evidence["dist_tree_sha256"] = _dist_tree_sha256(
                            Path(package_root)
                        )
            return self._refuse(
                cell_id=cell_id,
                session_id=session_id,
                project_key=project_key,
                first_failure=failed.name,
                anchor_id=(anchor.anchor_id if anchor is not None else None),
                evidence=evidence,
            )
        except Exception:
            return self._refuse(
                cell_id=cell_id,
                session_id=session_id,
                project_key=project_key,
                first_failure=current_check,
                anchor_id=(anchor.anchor_id if anchor is not None else None),
            )

        evidence = {
            "anchor_id": anchor.anchor_id,
            "canonical_entry_path": anchor.canonical_entry_path,
            "entry_owner_uid": anchor.entry_owner_uid,
            "entry_sha256": entry_sha256,
            "dist_tree_sha256": dist_tree_sha256,
            "manifest_name": manifest_name,
            "manifest_version": manifest_version,
            "channel_entry": anchor.channel_entry,
            "workspace_uuid": workspace_uuid,
            "surface_uuid": surface_uuid,
            "session_id": canonical_session,
            "profile_alias": profile_alias,
            "build_mtime": build_mtime,
            "prompt_match_sha256": prompt_match_sha256,
        }

        # The durable at-most-once claim: the unique live-dedup index on
        # control_operations is the CAS. The claim binds the exact
        # anchor, workspace, surface, and launch session (this launch's
        # one claude process) plus the exact matched prompt BEFORE any
        # keypress; a live duplicate or a claim-record failure means
        # zero keypresses.
        claim_key = (
            f"channel.confirm:{anchor.anchor_id}:{workspace_uuid}:"
            f"{surface_uuid}:{canonical_session}"
        )
        try:
            claim = self._control.record(
                kind="channel.confirm_claimed",
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                result={**evidence, "launch_argv": list(launch_argv)},
                dedup_key=claim_key,
            )
        except Exception:
            return self._refuse(
                cell_id=cell_id,
                session_id=session_id,
                project_key=project_key,
                first_failure="confirm_claim_failed",
                anchor_id=anchor.anchor_id,
            )
        if claim is None:
            return self._refuse(
                cell_id=cell_id,
                session_id=session_id,
                project_key=project_key,
                first_failure="confirm_already_claimed",
                anchor_id=anchor.anchor_id,
            )

        # LAST-MOMENT VERIFY-AND-CONFIRM (Sol correction a9cc6d5f,
        # packet 3): Enter is authorized only when the exact approved
        # dialog is freshly present on the exact bound surface at the
        # keypress boundary — proven by one bounded re-read immediately
        # before the press, never by the evidence the claim was
        # evaluated against. No key was sent on any anomaly here, so
        # the definite non-success refusal is recorded while the live
        # claim keeps refusing any blind retry.
        final_failure = self._final_boundary_failure(
            prompt_matcher, prompt_match_sha256
        )
        if final_failure is not None:
            return self._refuse(
                cell_id=cell_id,
                session_id=session_id,
                project_key=project_key,
                first_failure=final_failure,
                anchor_id=anchor.anchor_id,
            )

        try:
            self._confirm()
        except Exception:
            return self._ambiguous(
                cell_id=cell_id,
                session_id=session_id,
                project_key=project_key,
                anchor_id=anchor.anchor_id,
                claim_operation_id=claim.operation_id,
                stage="keypress",
            )

        operation = None
        with suppress(Exception):
            operation = self._control.record(
                kind="channel.auto_confirmed",
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                result=evidence,
            )
        if operation is None:
            # The keypress happened but its completion receipt did not
            # record — the outcome is AMBIGUOUS, never reported as
            # success: an explicit durable state is left and the live
            # claim keeps refusing any further Enter.
            return self._ambiguous(
                cell_id=cell_id,
                session_id=session_id,
                project_key=project_key,
                anchor_id=anchor.anchor_id,
                claim_operation_id=claim.operation_id,
                stage="completion_receipt",
            )
        self._journal(
            confirmed=True,
            cell_id=cell_id,
            session_id=session_id,
            anchor_id=anchor.anchor_id,
            first_failure=None,
        )
        return TrustVerdict(
            confirmed=True,
            anchor_id=anchor.anchor_id,
            receipt_operation_id=operation.operation_id,
        )

    def _final_boundary_failure(
        self, prompt_matcher: str, claimed_match_sha256: str
    ) -> str | None:
        """Re-read and fully re-validate the approved dialog at the
        keypress boundary; ``None`` authorizes the one Enter, any
        string names the invariant that broke (and no key is sent).

        The cmux CLI offers no atomic read-and-press, so this is the
        narrowest achievable window: one bounded live re-read through
        the caller-bound ``read_screen`` — bound at wiring time to the
        exact validated workspace/surface, so a replaced or vanished
        surface fails the read itself — re-validated in full: the
        anchor's fixed approved matcher must match the fresh text
        exactly once, and the matched dialog must be byte-identical
        (by sha256) to the one the durable claim was recorded against.

        RESIDUAL TOCTOU WINDOW, stated honestly: between this final
        read returning and the Enter landing on the surface there
        remains one unavoidable gap — the duration of the ``confirm``
        call itself — in which the pane could still mutate. No
        mechanism available to this process can close that gap; this
        check only shrinks it from
        watch-detection-to-keypress down to read-to-keypress.

        Failure names: ``final_read_failed`` (the re-read raised),
        ``final_prompt_missing`` (the prompt disappeared or a replaced
        surface shows other content), ``final_prompt_multiple`` (the
        match is no longer unique), ``final_prompt_drift`` (one match,
        but its content differs from the claimed evaluation's dialog).
        Each records the existing durable approval-required refusal:
        zero keys went out, so the outcome is definite — never
        ambiguous — and the retained claim still prevents blind retry.
        """

        try:
            text = self._read_screen()
        except Exception:
            return "final_read_failed"
        matches = list(re.finditer(prompt_matcher, text))
        if not matches:
            return "final_prompt_missing"
        if len(matches) > 1:
            return "final_prompt_multiple"
        fresh_sha256 = hashlib.sha256(matches[0].group(0).encode()).hexdigest()
        if fresh_sha256 != claimed_match_sha256:
            return "final_prompt_drift"
        return None

    def _refuse(
        self,
        *,
        cell_id: str,
        session_id: str,
        project_key: str,
        first_failure: str,
        anchor_id: str | None,
        evidence: dict[str, Any] | None = None,
    ) -> TrustVerdict:
        operation = None
        with suppress(Exception):
            operation = self._control.record(
                kind="channel.approval_required",
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                result={"first_failure": first_failure, **(evidence or {})},
                reason=(
                    f"CHANNEL CONFIRMATION REQUIRED: {first_failure} check "
                    "did not match the trusted anchor"
                ),
            )
        self._journal(
            confirmed=False,
            cell_id=cell_id,
            session_id=session_id,
            anchor_id=anchor_id,
            first_failure=first_failure,
        )
        return TrustVerdict(
            confirmed=False,
            anchor_id=anchor_id,
            first_failure=first_failure,
            receipt_operation_id=(
                operation.operation_id if operation is not None else None
            ),
        )

    def _ambiguous(
        self,
        *,
        cell_id: str,
        session_id: str,
        project_key: str,
        anchor_id: str,
        claim_operation_id: str,
        stage: str,
    ) -> TrustVerdict:
        """Record the explicit durable ambiguous state after the
        external action: the keypress failed (``stage="keypress"``) or
        its completion receipt did not record
        (``stage="completion_receipt"``). EVERY ambiguous outcome is a
        non-success verdict (``confirmed=False``,
        ``first_failure="confirm_outcome_ambiguous"``). The claim stays
        live, so nothing blindly retries — recovery is an operator
        verifying the surface and acknowledging the claim and this
        state."""

        detail = (
            "the keypress failed"
            if stage == "keypress"
            else "the completion receipt did not record"
        )
        operation = None
        with suppress(Exception):
            operation = self._control.record(
                kind="channel.confirm_ambiguous",
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                result={
                    "anchor_id": anchor_id,
                    "claim_operation_id": claim_operation_id,
                    "stage": stage,
                },
                reason=(
                    f"CHANNEL CONFIRM AMBIGUOUS: {detail} after the "
                    "durable claim; verify the surface manually and "
                    "acknowledge the claim to recover"
                ),
                dedup_key=f"channel.confirm_ambiguous:{claim_operation_id}",
            )
        first_failure = "confirm_outcome_ambiguous"
        self._journal(
            confirmed=False,
            cell_id=cell_id,
            session_id=session_id,
            anchor_id=anchor_id,
            first_failure=first_failure,
        )
        return TrustVerdict(
            confirmed=False,
            anchor_id=anchor_id,
            first_failure=first_failure,
            receipt_operation_id=(
                operation.operation_id if operation is not None else None
            ),
        )

    def _journal(
        self,
        *,
        confirmed: bool,
        cell_id: str,
        session_id: str,
        anchor_id: str | None,
        first_failure: str | None,
    ) -> None:
        """Best-effort domain-event audit trail alongside the durable
        control-operation receipt, which remains the authoritative
        record regardless of whether this append succeeds."""

        payload: dict[str, object] = {
            "cell_id": cell_id,
            "session_id": session_id,
        }
        if first_failure is not None:
            payload["first_failure"] = first_failure
        with suppress(Exception), self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=(
                        "channel_trust.confirmed"
                        if confirmed
                        else "channel_trust.refused"
                    ),
                    aggregate_type="channel_trust_anchor",
                    aggregate_id=(anchor_id or cell_id),
                    payload=payload,
                ),
            )

    def _project_key_for(self, cell_id: str) -> str:
        row = self._database.execute(
            "SELECT project_key FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        return "" if row is None else str(row["project_key"])
