"""Typed cmux control port and argv-safe local CLI adapter.

INFRA-185: Hermes and Claude project leads become directly observable in
cmux while durable SQLite/event state stays authoritative. This module is
the only place that touches the cmux CLI. Business services consume the
:class:`CmuxControlPort` protocol with typed workspace/surface identities —
never shell strings and never terminal screen content. The adapter builds
argv lists from a fixed allow-list of metadata commands, so arbitrary
screen reads, free text, and caller-chosen keystrokes remain structurally
impossible except for four bounded fixed-shape operations:
``deliver_intake_envelope`` (closed-grammar intake signal),
``read_screen`` (read-only channel verification),
``confirm_channel_dialog`` (exactly one non-parameterizable Enter
keypress for INFRA-197 v5.1 operator-decision approval), and
``send_adoption_probe`` (INFRA-370 follow-up: one fixed, non-
parameterizable harmless probe line -- except for a per-call
correlation nonce, the ONLY variable it accepts -- for ``cmux_surfaces.
CmuxAdoptionBarrier.bounded_inference`` to positively classify a seat as
freshly healthy, never just "not observed capped"). None can carry
caller-chosen keys or free text. ``send_adoption_probe_if_empty``
(2026-09-17 operator live-test correction, INFRA-370 defect 1; Sol
correction f53b8ff7 packet 2) composes ``read_screen`` and
``send_adoption_probe`` -- both already in this list -- as TWO
sequential cmux round trips. It is NOT atomic and is never described
as such: the cmux CLI on this host (verified 2026-09-17 against
``cmux --help`` and ``cmux capabilities``: ``surface.read_text``,
``surface.send_text``, ``surface.send_key``, ``terminal.input``,
``terminal.paste``) offers no compare-and-send verb and no pane-input
lock. The adapter therefore FAILS CLOSED: that method refuses to send
anything unless the caller holds a :class:`PaneInputToken` from a
:class:`PaneInputOwnership` port -- an exclusive pane-input ownership
mechanism that excludes operator input for the whole check-and-send
interval -- which the production adapter does NOT implement (nothing in
this module can grant one). It authenticates through the
``CMUX_SOCKET_PASSWORD`` environment variable only: the socket password
never appears in argv, exceptions, logs, or durable payloads.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from hermes_orchestrator.channel_names import (
    CHANNEL_ENTRY as CHANNEL_ENTRY,  # re-exported for cmux_surfaces
)
from hermes_orchestrator.channel_names import (
    CHANNEL_ENTRY_MAX_LENGTH,
)

CMUX_SOCKET_PASSWORD_ENV = "CMUX_SOCKET_PASSWORD"

CMUX_KEYCHAIN_SERVICE = "hermes-orchestrator-cmux"

_ACCESS_DENIED_MARKER = b"Access denied"

_UUID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

# cmux 0.64.22 acknowledges a mutation with a short numeric ref such as
# "OK workspace:14" instead of a UUID. Exactly this shape — and nothing
# else — may be accepted as an intermediate response.
_SHORT_WORKSPACE_ACK = re.compile(r"^OK\s+workspace:\d+$")

# The complete grammar of the bounded intake signal: one envelope kind,
# one 32-hex durable packet id, and exactly one trailing newline (the
# Return, submitted together with the envelope in one send operation).
# cmux is the signal plane only — the packet itself lives in durable
# SQLite and never rides this channel. INFRA-181 adds a fifth kind,
# HERMES_LEAD_WAKE, for the durable lead-terminal-wake outbox
# (lead_wakes.py / wake_routes.py): the grammar stays exactly as
# closed — one allowed kind, one 32-hex id, one trailing newline.
INTAKE_SIGNAL_PATTERN = re.compile(
    r"^(HERMES_CORRECTION_READY|HERMES_WORK_READY"
    r"|HERMES_ASSIGNMENT_READY|HERMES_CONTROL_READY"
    # INFRA-419: the durable seat-packet kind (INFRA-393 slice 2), which
    # ``lead_intake.INTAKE_ENVELOPE_PATTERN``, ``channel_events`` and
    # ``lead_intake_deliveries`` (migration 0128) already admit. Same
    # closed shape; without it a seat packet could never be signalled.
    r"|HARNESS_PACKET_READY"
    r"|HERMES_LEAD_WAKE) [0-9a-f]{32}\n$"
)

# INFRA-370 follow-up (2026-09-17 operator live-test correction): the
# one bounded probe line ``CmuxAdoptionBarrier.bounded_inference``
# (cmux_surfaces.py) may send to a seat's pane to positively distinguish
# a freshly healthy seat from one it merely failed to observe as
# capped. The wording is fixed here as a module constant, exactly like
# ``confirm_channel_dialog``'s Enter keypress; the ONLY variable is a
# per-call correlation nonce, so ``bounded_inference`` can tell ITS OWN
# fresh reply apart from a stale reply left over from an earlier probe,
# or from old chat content that happens to contain the bare word
# "READY". ``adoption_probe_text``/``adoption_probe_reply`` are the
# sole way to build the text and the expected reply; both validate the
# nonce against ``ADOPTION_PROBE_NONCE_PATTERN`` before building
# anything, so no caller can smuggle arbitrary text through the nonce
# argument. Harmless if replayed (it only asks for a reply). The
# trailing newline is the Return, submitted together with the text in
# one send operation — the same shape ``deliver_intake_envelope``
# already uses.
ADOPTION_PROBE_REPLY = "READY"
#: A per-call nonce must match this exactly: 12 lowercase hex
#: characters (``uuid.uuid4().hex[:12]``), the same bounded shape as
#: other durable ids in this codebase. This is the only free variable
#: ``adoption_probe_text``/``adoption_probe_reply`` accept.
ADOPTION_PROBE_NONCE_PATTERN = re.compile(r"^[0-9a-f]{12}$")


def adoption_probe_reply(nonce: str) -> str:
    """The exact reply word ``adoption_probe_text(nonce)`` asks for.

    Raises ``ValueError`` unless ``nonce`` matches
    ``ADOPTION_PROBE_NONCE_PATTERN``.
    """

    if ADOPTION_PROBE_NONCE_PATTERN.fullmatch(nonce) is None:
        raise ValueError(
            "adoption probe nonce must be exactly 12 lowercase hex characters"
        )
    return f"{ADOPTION_PROBE_REPLY}-{nonce}"


def adoption_probe_text(nonce: str) -> str:
    """The one bounded, per-call adoption-probe line for ``nonce``.

    Everything but ``nonce`` is a fixed literal; ``nonce`` itself is
    validated (see :func:`adoption_probe_reply`) before it is ever
    interpolated, so this can never carry caller-chosen free text.
    """

    return (
        "Reply with exactly the word "
        f"{adoption_probe_reply(nonce)} and nothing else.\n"
    )


# INFRA-370 defect-1 fix (2026-09-17 operator live-test correction): the
# live composer/prompt glyph marking a still-uncommitted operator draft,
# in this exact pane format's own convention. Hoisted here -- the lower
# module in this package's dependency direction (``cmux_surfaces``
# already imports FROM ``cmux``, never the reverse) -- so
# ``send_adoption_probe_if_empty``'s own pre-send recheck and
# ``cmux_surfaces.CmuxAdoptionBarrier``'s early pre-probe bail share ONE
# detector that can never drift into two different answers for the same
# screen.
_LIVE_DRAFT_LINE = re.compile(r"^❯\s*(?P<draft>\S.*)$")  # noqa: RUF001


def staged_draft_line(screen: str) -> str | None:
    """The staged operator draft on ``screen``'s live composer line, or
    ``None`` when the composer is empty (or absent from this read).

    Deliberately narrow: this only needs to know whether ANY text
    currently sits in the live, unsubmitted composer -- never to
    classify multi-line quoted transcript content.
    """

    for raw in screen.splitlines():
        match = _LIVE_DRAFT_LINE.match(raw.strip())
        if match is not None:
            draft = match.group("draft").strip()
            return draft or None
    return None


# The complete cmux vocabulary this orchestrator may speak. Everything is
# workspace/surface lifecycle or sanitized metadata display. Screen and
# input commands (read-screen, capture-pane, send, send-key, pipe-pane)
# are deliberately absent: cmux output can never become orchestration
# input, so screen content cannot advance issue state. INFRA-191 adds
# exactly two verbs, characterized against the live CLI: ``respawn-pane``
# (restart a validated command in an existing materialized terminal, the
# same trust level as ``new-workspace --command``) and ``top``
# (structured JSON process metadata per pane/surface — never screen
# content). The stale "no pane-split verb" premise is retired: cmux
# exposes ``new-split``/``new-pane``, but a split pane in an unfocused
# workspace never materializes its terminal (characterized live:
# "Surface is not a terminal", and the pane is dropped), so the
# two-pane lifecycle speaks the eager ``new-workspace --layout`` form
# of the already-allowed create verb instead. INFRA-459 adds
# ``workspace-group``: pure metadata (``list --json``, a read-only
# listing) and placement (``add``, which project folder a workspace's
# sidebar entry sits inside), the same trust level as
# ``rename-workspace``'s own cosmetic title write -- never screen
# content, never an input surface. Characterized read-only against the
# live CLI (the coordinator's own ``workspace-group add``/``list
# --json`` check, quoted in this module's docstrings); the flag shapes
# used here follow that check exactly.
_ALLOWED_COMMANDS = frozenset(
    {
        "ping",
        "new-workspace",
        "new-pane",
        "close-surface",
        "respawn-pane",
        "top",
        "list-workspaces",
        "list-pane-surfaces",
        "close-workspace",
        "rename-workspace",
        "workspace-group",
        "select-workspace",
        "surface",
        "set-status",
        "clear-status",
        "set-progress",
        "clear-progress",
        "notify",
        "agent-hibernation",
    }
)

# INFRA-295: the ONE structural bound every pane/resume command is
# validated against, DERIVED from the known components of the longest
# command the Harness itself composes -- the managed env-prefixed
# classic channel resume command -- never a duplicated magic constant.
# Live trigger: after INFRA-291 the composed managed resume command was
# 553 printable characters and a fixed ``{1,500}`` bound refused a
# command the Harness had built, after replacement state was already
# allocated. Every component below is itself bounded by the validator
# that admits it (``cmux_surfaces.classic_resume_command`` /
# ``classic_channel_command``, ``managed_resume_env_prefix``) -- paths
# by the platform absolute-path bound, never a per-component limit --
# so the sum is the exact maximum a legitimately composed command can
# reach and the injection grammar (one printable-ASCII line, no
# newline or control character) is unchanged.
SKIP_PERMISSIONS_FLAG = "--dangerously-skip-permissions"
#: INFRA-394: ``CHANNEL_ENTRY`` is imported from ``channel_names`` (the
#: ONE canonicalisation) rather than mirrored as a literal here, so the
#: composed launch line, the captured trust anchor and the gate can
#: never disagree about what this channel is called.
#: A canonical UUID's text length (``str(uuid.UUID(...))``).
UUID_TEXT_LENGTH = 36
#: The longest model identifier ``cmux_surfaces._MODEL_VALUE`` admits.
MODEL_VALUE_MAX_LENGTH = 64
#: The longest ABSOLUTE path any composed command component may carry
#: (the managed cmux binary, a prompt/instructions file, a channel
#: config): the platform's absolute-path bound, ``PATH_MAX`` -- 1024 on
#: macOS (``<sys/syslimits.h>``), the platform every managed cmux seat
#: runs on. This is a full-path bound, NOT the 255-byte per-component
#: (``NAME_MAX``) limit: a valid deep multi-segment path stays
#: admissible exactly as the path grammars always admitted it, while
#: the derived command bound below stays finite and defensible. A path
#: longer than this cannot exist on the platform, so the check never
#: rejects a real file.
MAX_COMMAND_PATH_LENGTH = 1024
_MANAGED_RESUME_HOOKS_DISABLED_TOKEN = "CMUX_CLAUDE_HOOKS_DISABLED=1"
_MANAGED_RESUME_BIN_PREFIX = "CMUX_CLAUDE_HOOK_CMUX_BIN="
#: INFRA-398: the OPTIONAL third token -- the lane role the seat
#: was launched into (``codex_ponytail_guard.LANE_ROLE_ENV``,
#: spelled literally here for the same reason the two above are:
#: this module owns the grammar and imports nothing to express it).
#: A respawn resends the STORED command, so a review seat whose
#: Ponytail gate is decided from its environment keeps that gate
#: across ``restart-stalled-lead``/``adopt-hooks`` only if this
#: string carries it. Exactly one value is admitted, and the token
#: is always absent for every other lane.
_MANAGED_RESUME_LANE_ROLE_TOKEN = "HARNESS_LANE_ROLE=review"
#: INFRA-436: the OPTIONAL fourth token -- the context ceiling the seat
#: was launched under. Claude Code reads
#: ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` at process start and
#: auto-summarizes once the conversation reaches that many tokens
#: (measured: without it a lead runs to ~966k and averages ~486k of
#: context on EVERY message, which is 61% of the fleet's cache reads).
#: The stored string carries it, but that is necessary, not
#: sufficient: a respawn REPLACES the stored prefix with the one
#: ``production_managed_launch_evidence`` rebuilds, so that builder
#: re-derives the ceiling from the current policy -- exactly as it does
#: the lane-role token above.
#: The token is absent whenever the ceiling is disabled, so that
#: configuration's stored command stays byte-identical to before.
_MANAGED_RESUME_AUTO_COMPACT_PREFIX = "CLAUDE_CODE_AUTO_COMPACT_WINDOW="
#: INFRA-610 (correction 8364c2c5 E): the OPTIONAL last token -- the
#: one launch environment override (``profiles.LAUNCH_ENV_OVERRIDES``),
#: so a respawned seat keeps it. Exactly this string, only when the
#: environment carries exactly this value; absent otherwise, so a
#: stored command without it parses exactly as before.
_MANAGED_RESUME_VITEST_TRACE_TOKEN = "VITEST_BROWSER_TRACE=off"
#: The environment variable itself, spelled once.
AUTO_COMPACT_WINDOW_ENV = _MANAGED_RESUME_AUTO_COMPACT_PREFIX.rstrip("=")
#: The widest admissible ceiling, in digits: a bare positive decimal of
#: at most seven digits (9,999,999 tokens -- an order of magnitude
#: above the largest context window any bound model has). This keeps
#: the derived command bound finite for the same reason every other
#: component here is bounded.
AUTO_COMPACT_WINDOW_MAX_DIGITS = 7
#: The narrowest and widest ceilings Claude Code will actually honour,
#: read off the installed binary (2.1.280): ``claude --help`` documents
#: ``--autocompact <auto|tokens>`` as "100k-1M tokens" and the
#: ``/autocompact`` dialog carries the same two bounds. OUTSIDE this
#: range the value is not refused, it is silently changed: the env
#: resolver clamps up with ``Math.max(min, effective)``, so a 50,000
#: ceiling is a 100,000 ceiling, and anything past
#: :data:`AUTO_COMPACT_WINDOW_MAX_DIGITS` digits composes no token at
#: all, i.e. launches with NO ceiling. ``PolicyConfig`` bounds its own
#: field to this range (``0`` still means disabled) so a configuration
#: cannot mean something other than what it says.
MIN_LEAD_CONTEXT_CEILING_TOKENS = 100_000
MAX_LEAD_CONTEXT_CEILING_TOKENS = 1_000_000
#: ``PolicyConfig.lead_context_ceiling_tokens``'s default -- the
#: ceiling policy gives every managed lead seat unless it is
#: configured otherwise: ``PolicyConfig.context_window_tokens``, the
#: context window this policy already declares for a bound model.
#: Spelled here, beside the token grammar that carries it, so the value
#: and its grammar cannot drift apart.
#:
#: The number is 200,000 rather than the 160,000 the first candidate
#: proposed (``context_window_tokens`` x ``context_rotate_percent``)
#: because ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` is read from
#: ``process.env`` and is therefore PROCESS-wide: it caps the lead's
#: subagents too, and the measured subagent mean is 170,107 tokens per
#: message -- above 160,000. A ceiling at or above that mean does not
#: force a child to compact mid-task; one below it does, and a
#: compacted child has no handoff and no re-brief. 200,000 still
#: replays to 129,848 tokens per message, a 3.72x improvement.
#: See ``docs/infra-436-diagnosis.md`` and the disposition table in
#: ``docs/infra-436-candidate-notes.md``.
DEFAULT_LEAD_CONTEXT_CEILING_TOKENS = 200_000
_AUTO_COMPACT_WINDOW_VALUE = re.compile(
    rf"^[1-9][0-9]{{0,{AUTO_COMPACT_WINDOW_MAX_DIGITS - 1}}}$"
)


def auto_compact_window_token(value: object) -> str | None:
    """The exact ``CLAUDE_CODE_AUTO_COMPACT_WINDOW=<n>`` token for
    ``value``, or ``None`` when it is not a bare positive decimal of at
    most :data:`AUTO_COMPACT_WINDOW_MAX_DIGITS` digits.

    ``None``/``0``/``""`` (the ceiling turned off) answer ``None`` --
    the one supported way to get a launch with no ceiling at all, and
    the reason a disabled ceiling composes the same command it always
    did.
    """

    if value is None:
        return None
    # Deliberately NOT stripped: the value is also what the process is
    # really launched with, so normalizing ``"160000 "`` here would
    # store a command that disagrees with the environment it describes.
    # Anything but the exact bare decimal is unusable, and the prefix
    # refuses rather than paper over the difference.
    text = str(value)
    if _AUTO_COMPACT_WINDOW_VALUE.fullmatch(text) is None:
        return None
    return f"{_MANAGED_RESUME_AUTO_COMPACT_PREFIX}{text}"


def _is_auto_compact_token(token: str) -> bool:
    """Whether ``token`` is an admissible ceiling token, exactly as
    :func:`auto_compact_window_token` composes one."""

    if not token.startswith(_MANAGED_RESUME_AUTO_COMPACT_PREFIX):
        return False
    value = token[len(_MANAGED_RESUME_AUTO_COMPACT_PREFIX) :]
    return _AUTO_COMPACT_WINDOW_VALUE.fullmatch(value) is not None


def managed_resume_command_max_length() -> int:
    """The maximum length of a command the Harness composes: the managed
    env prefix plus the longest classic channel resume command."""

    env_prefix = (
        len("env ")
        + len(_MANAGED_RESUME_HOOKS_DISABLED_TOKEN)
        + len(" ")
        + len(_MANAGED_RESUME_BIN_PREFIX)
        + MAX_COMMAND_PATH_LENGTH
        + len(" ")
        + len(_MANAGED_RESUME_LANE_ROLE_TOKEN)
        + len(" ")
        # INFRA-436: the optional context-ceiling token.
        + len(_MANAGED_RESUME_AUTO_COMPACT_PREFIX)
        + AUTO_COMPACT_WINDOW_MAX_DIGITS
        + len(" ")
    )
    classic = (
        len("claude --session-id ")
        + UUID_TEXT_LENGTH
        + len(" ")
        + len(SKIP_PERMISSIONS_FLAG)
        + len(" --model ")
        + MODEL_VALUE_MAX_LENGTH
        + len(" --append-system-prompt-file ")
        + MAX_COMMAND_PATH_LENGTH
        + len(" --mcp-config ")
        + MAX_COMMAND_PATH_LENGTH
        # INFRA-556 Token S4: the optional ``--strict-mcp-config``
        # token ``classic_channel_command`` inserts here when the
        # worker seat's strict-MCP-config policy is on. Counted
        # unconditionally (the bound is a ceiling, not a live
        # measurement) so a strict-mode command never exceeds it.
        + len(" --strict-mcp-config")
        + len(" --dangerously-load-development-channels ")
        + CHANNEL_ENTRY_MAX_LENGTH
    )
    return env_prefix + classic


#: The shared structural bound (INFRA-295) -- see
#: :func:`managed_resume_command_max_length`.
RESPAWN_COMMAND_MAX_LENGTH = managed_resume_command_max_length()

# A pane command is one printable-ASCII line: no newlines, control
# characters, or unbounded length, so a single validated command — and
# nothing more — reaches a surface's shell.
_RESPAWN_COMMAND = re.compile(rf"^[ -~]{{1,{RESPAWN_COMMAND_MAX_LENGTH}}}$")


class RespawnCommandRefused(ValueError):
    """A pane/resume command is not one bounded printable-ASCII line."""


class ConsoleUrlRefused(ValueError):
    """A console URL is not the bounded loopback shape this port allows."""


# INFRA-341 slice A: the operations console runs a browser surface at a
# loopback URL, never anything a caller could turn into an exfiltration
# vector. Only ``http://127.0.0.1:<port>/...`` or
# ``http://localhost:<port>/...`` — no userinfo, no query string, no
# fragment — is accepted, so a token can never ride a cmux-composed
# browser URL: the console's own login flow (redirecting to ``/login``)
# carries whatever session proof it needs without ever putting it on
# this command line.
_CONSOLE_URL = re.compile(
    r"^http://(?P<host>127\.0\.0\.1|localhost):(?P<port>[0-9]{1,5})"
    r"(?P<path>/[A-Za-z0-9._~/-]*)?$"
)


def validate_console_url(url: str, *, what: str = "a console URL") -> str:
    """Refuse anything but a bounded loopback console URL; returns
    ``url`` unchanged.

    Exactly ``http://127.0.0.1:<port>/...`` or
    ``http://localhost:<port>/...`` is accepted: no userinfo, no query
    string, no fragment (the path charset excludes ``?``, ``#`` and
    ``@`` outright, so those shapes never match at all).
    """

    if not isinstance(url, str):
        raise ConsoleUrlRefused(f"{what} must be a string")
    match = _CONSOLE_URL.fullmatch(url)
    if match is None:
        raise ConsoleUrlRefused(
            f"{what} must be a bounded http://127.0.0.1|localhost:<port> "
            "URL with no userinfo, query string, or fragment"
        )
    port = int(match.group("port"))
    if not 1 <= port <= 65535:
        raise ConsoleUrlRefused(f"{what} port must be between 1 and 65535")
    return url


def validate_respawn_command(command: str, *, what: str = "a respawn command") -> str:
    """Refuse anything but one bounded printable-ASCII line
    (:data:`RESPAWN_COMMAND_MAX_LENGTH`); returns ``command`` unchanged.

    INFRA-295: the ONE validator the port (``respawn_surface``,
    ``set_surface_resume``, the two-pane create), the managed launch
    composer (``cmux_surfaces.compose_managed_resume_command``), and
    ``lead_restart._validate_resume_command`` all share, so a command
    the Harness composes and a command the Harness later re-validates
    can never disagree.
    """

    if not isinstance(command, str) or _RESPAWN_COMMAND.fullmatch(command) is None:
        raise RespawnCommandRefused(f"{what} must be one bounded printable line")
    return command

# Reviewer correction (5c86b7d6 packet 3): the resume-command grammar
# extension, deliberate and narrow -- an optional leading
# ``env CMUX_CLAUDE_HOOKS_DISABLED=1 CMUX_CLAUDE_HOOK_CMUX_BIN=<path>``
# prefix, exactly these two variables, exactly these value shapes, in
# this exact order, before the ordinary ``claude --resume <session>
# ...`` form -- never a bare ``env`` with anything else. Lives here,
# never in ``lead_restart.py`` (which imports it) or
# ``cmux_surfaces.py`` (ditto), so the ONE place a managed seat's
# stored resume command is actually built and the ONE place a stored
# command is re-validated before every respawn can never drift apart.
# ``_RESPAWN_COMMAND`` above already accepts this shape unchanged (it
# is still one bounded printable-ASCII line); this is the STRICTER
# shape check on top of it.
#: An absolute path with no spaces or shell metacharacters -- letters,
#: digits, ``/`` (a real path has more than one segment), and a
#: conservative punctuation set safe to embed unquoted inside a
#: ``shlex``-parsed command line -- bounded by the platform absolute-
#: path bound ``MAX_COMMAND_PATH_LENGTH`` (a full-path bound, so deep
#: multi-segment paths are admitted exactly as before).
_SAFE_ABSOLUTE_BIN_PATH = re.compile(
    rf"^/[A-Za-z0-9_./,:@%+=-]{{1,{MAX_COMMAND_PATH_LENGTH - 1}}}$"
)


def managed_resume_env_prefix(env: Mapping[str, str]) -> str | None:
    """The exact ``env K=V K=V`` prefix a managed seat's resume command
    carries, or ``None`` when the environment cannot be safely
    expressed this way: ``CMUX_CLAUDE_HOOKS_DISABLED`` is not exactly
    ``"1"``, or ``CMUX_CLAUDE_HOOK_CMUX_BIN`` is missing or not a bare
    absolute path free of spaces and shell metacharacters, or
    ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` is present but is not a bare
    positive decimal. A caller building a stored/respawned command
    falls back to the plain unprefixed form in that case."""

    if env.get("CMUX_CLAUDE_HOOKS_DISABLED") != "1":
        return None
    cmux_bin = env.get("CMUX_CLAUDE_HOOK_CMUX_BIN")
    if not cmux_bin or _SAFE_ABSOLUTE_BIN_PATH.fullmatch(cmux_bin) is None:
        return None
    prefix = (
        f"env {_MANAGED_RESUME_HOOKS_DISABLED_TOKEN} "
        f"{_MANAGED_RESUME_BIN_PREFIX}{cmux_bin}"
    )
    # INFRA-398: appended only for the one lane that carries it, so
    # every other lane's stored command is byte-identical to before.
    lane_key, _, lane_value = _MANAGED_RESUME_LANE_ROLE_TOKEN.partition("=")
    if env.get(lane_key) == lane_value:
        prefix = f"{prefix} {_MANAGED_RESUME_LANE_ROLE_TOKEN}"
    # INFRA-436: appended only when this launch carries a context
    # ceiling, for the same reason -- a launch with no ceiling stores
    # byte-identically to before. An unusable value is NOT silently
    # dropped from the environment and kept out of the command: the
    # environment itself cannot be expressed as a prefix, so the whole
    # prefix refuses and the caller falls back to the plain form,
    # exactly as it does for an unusable cmux binary path.
    window = env.get(AUTO_COMPACT_WINDOW_ENV)
    if window is not None:
        token = auto_compact_window_token(window)
        if token is None:
            return None
        prefix = f"{prefix} {token}"
    trace_key, _, trace_value = _MANAGED_RESUME_VITEST_TRACE_TOKEN.partition("=")
    if env.get(trace_key) == trace_value:
        prefix = f"{prefix} {_MANAGED_RESUME_VITEST_TRACE_TOKEN}"
    return prefix


def resume_command_after_managed_env_prefix(
    tokens: Sequence[str],
) -> tuple[str, ...] | None:
    """``tokens`` (an already ``shlex.split`` resume command) with the
    leading managed-env prefix stripped, when present.

    * No leading ``env`` token at all: ``tokens`` returned unchanged
      (there is nothing to strip -- the plain, pre-correction shape).
    * A leading ``env`` token followed by anything other than EXACTLY
      the two required ``KEY=VALUE`` tokens, in this order, with a
      safe absolute bin path: ``None`` (invalid -- never partially
      matched).
    * A leading ``env`` token followed by exactly the valid prefix:
      the remaining tokens (the ``claude ...`` portion) alone, after
      the three optional trailing tokens (the review lane role,
      INFRA-398; the context ceiling, INFRA-436; the Vitest trace
      override, INFRA-610) when they are present in that order.
    """

    if not tokens or tokens[0] != "env":
        return tuple(tokens)
    if len(tokens) < 3:
        return None
    if tokens[1] != _MANAGED_RESUME_HOOKS_DISABLED_TOKEN:
        return None
    if not tokens[2].startswith(_MANAGED_RESUME_BIN_PREFIX):
        return None
    bin_path = tokens[2][len(_MANAGED_RESUME_BIN_PREFIX) :]
    if _SAFE_ABSOLUTE_BIN_PATH.fullmatch(bin_path) is None:
        return None
    # INFRA-398: the optional lane-role token, admitted ONLY as this
    # exact string in this exact position. Anything else after the bin
    # path is not a prefix token and the ``claude ...`` portion starts
    # there, exactly as before.
    index = 3
    if list(tokens[index : index + 1]) == [_MANAGED_RESUME_LANE_ROLE_TOKEN]:
        index += 1
    # INFRA-436: the optional ceiling token, admitted only in this
    # exact position and only in its exact composed shape. Anything
    # else -- including a malformed ceiling -- is not a prefix token,
    # so the ``claude ...`` portion starts there and the caller's own
    # argv check refuses it, exactly as before.
    if index < len(tokens) and _is_auto_compact_token(tokens[index]):
        index += 1
    # INFRA-610: the optional launch-override token, exact string, last.
    if list(tokens[index : index + 1]) == [_MANAGED_RESUME_VITEST_TRACE_TOKEN]:
        index += 1
    return tuple(tokens[index:])


def managed_route_prefix_length(tokens: Sequence[str]) -> int | None:
    """The closed code-owned route wrapper, optionally with an explicit cwd."""
    if not (
        len(tokens) > 9
        and tokens[1] == "--repo-root"
        and Path(tokens[2]).is_absolute()
        and tokens[3] == "--state-dir"
        and Path(tokens[4]).is_absolute()
        and tokens[0] == str(Path(tokens[4]) / "bin" / "hermes-orchestrator")
        and tuple(tokens[5:7]) == ("claude-launch", "--route")
        and re.fullmatch(r"[a-zA-Z0-9_-]+", tokens[7])
    ):
        return None
    if tokens[8] == "--":
        return 9
    if (
        len(tokens) > 11
        and tokens[8] == "--cwd"
        and Path(tokens[9]).is_absolute()
        and tokens[10] == "--"
    ):
        return 11
    return None


#: INFRA-587: the CLI subcommand a granted seat's launch runs first. It
#: reads the seat's granted account credential from the Keychain and
#: execs the rest of the command with it in that child's environment
#: only (``account_credentials.seat_credential_exec``).
SEAT_CREDENTIAL_EXEC_COMMAND = "seat-credential-exec"
#: A cell id as the credential wrapper may name it: bare, no spaces or
#: shell metacharacters (``reviewer-seat:<project>`` included).
_CREDENTIAL_CELL = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]{0,127}")
#: The grant the launch was composed for: an ``account_grant.recorded``
#: event id (``events._uuid7``).
_CREDENTIAL_GRANT = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
#: The launch attempt the wrapper runs for (critique B1 of correction
#: 57590d49): the ``managed_launches.launch_id`` its refusal is keyed to
#: -- an id (``uuid4().hex``, or ``NO_LAUNCH_ID``), never a secret.
_CREDENTIAL_LAUNCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
#: The runtime's own interpreter, by absolute path (a venv's
#: ``bin/python`` or ``bin/python3.13``), never a bare name.
_CREDENTIAL_INTERPRETER = re.compile(r"python[0-9.]*")
#: The interpreter flags the wrapper always runs with: ``-I`` (isolated
#: mode) ignores ``PYTHONPATH``/``PYTHONHOME`` and every other
#: ``PYTHON*`` variable, the user site directory, and the working
#: directory, so a caller's environment or a shadow ``hermes_orchestrator``
#: package in the pane's cwd can never replace the code that reads the
#: Keychain.
SEAT_CREDENTIAL_INTERPRETER_FLAGS = ("-I",)
#: Tokens before the wrapped command: interpreter, -I, -m
#: hermes_orchestrator, --repo-root R, --state-dir S,
#: seat-credential-exec, --cell C, --grant G, --launch L, --.
SEAT_CREDENTIAL_PREFIX_LENGTH = 16


@dataclass(frozen=True, slots=True)
class SeatCredentialWrapper:
    """The parsed closed seat-credential wrapper (INFRA-587)."""

    interpreter: str
    repo_root: str
    state_dir: str
    cell_id: str
    #: The ``account_grant.recorded`` event id the launch was composed
    #: for: ``grant list`` calls a launch ``effective`` only when this
    #: is the cell's current grant.
    grant_id: str
    #: The ``managed_launches.launch_id`` this launch attempt is (or will
    #: be) recorded under; the wrapper keys its refusal to it.
    launch_id: str
    length: int = SEAT_CREDENTIAL_PREFIX_LENGTH


def parse_seat_credential_prefix(
    tokens: Sequence[str],
) -> SeatCredentialWrapper | None:
    """The closed code-owned seat-credential wrapper at the start of
    ``tokens``, or ``None``. Something must follow the ``--``."""

    if not (
        len(tokens) > SEAT_CREDENTIAL_PREFIX_LENGTH
        and Path(tokens[0]).is_absolute()
        and _CREDENTIAL_INTERPRETER.fullmatch(Path(tokens[0]).name) is not None
        and tuple(tokens[1:5])
        == (
            *SEAT_CREDENTIAL_INTERPRETER_FLAGS,
            "-m",
            "hermes_orchestrator",
            "--repo-root",
        )
        and Path(tokens[5]).is_absolute()
        and tokens[6] == "--state-dir"
        and Path(tokens[7]).is_absolute()
        and tokens[8] == SEAT_CREDENTIAL_EXEC_COMMAND
        and tokens[9] == "--cell"
        and _CREDENTIAL_CELL.fullmatch(tokens[10]) is not None
        and tokens[11] == "--grant"
        and _CREDENTIAL_GRANT.fullmatch(tokens[12]) is not None
        and tokens[13] == "--launch"
        and _CREDENTIAL_LAUNCH.fullmatch(tokens[14]) is not None
        and tokens[15] == "--"
    ):
        return None
    return SeatCredentialWrapper(
        interpreter=tokens[0],
        repo_root=tokens[5],
        state_dir=tokens[7],
        cell_id=tokens[10],
        grant_id=tokens[12],
        launch_id=tokens[14],
    )


def find_seat_credential_prefix(command: str | None) -> SeatCredentialWrapper | None:
    """The seat-credential wrapper inside a stored launch ``command``
    (after any managed ``env`` prefix), or ``None``."""

    if not command:
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    for index in range(len(tokens)):
        parsed = parse_seat_credential_prefix(tokens[index:])
        if parsed is not None:
            return parsed
    return None


def seat_credential_prefix(
    *,
    repo_root: Path,
    state_dir: Path,
    cell_id: str,
    grant_id: str,
    launch_id: str,
    interpreter: str | None = None,
) -> tuple[str, ...]:
    """The exact closed wrapper a granted seat's command starts with.

    It names the cell, the grant's event id and the launch attempt's
    ``managed_launches.launch_id`` (the row its refusal is keyed to),
    never the account or its credential: those are resolved by the
    wrapper at exec time, so no command string, argv, launch record or
    pane ever carries either.

    Correction 760829dc packet 1: it runs the runtime's own interpreter
    (``sys.executable``, the venv the composing harness process runs in)
    as ``-m hermes_orchestrator`` -- never the ``<state>/bin/hermes-
    orchestrator`` launcher, whose ``export PATH=...`` and ``uv run``
    would hand the seat (and every tool it spawns) the launcher's PATH
    and the runtime's ``VIRTUAL_ENV``. The interpreter path is not
    resolved: a venv's ``bin/python`` symlink is what selects the venv.
    ``-I`` keeps the caller's ``PYTHON*`` variables and cwd out of the
    wrapper's own import path; they still reach ``claude`` unchanged.
    """

    prefix = (
        sys.executable if interpreter is None else interpreter,
        *SEAT_CREDENTIAL_INTERPRETER_FLAGS,
        "-m",
        "hermes_orchestrator",
        "--repo-root",
        str(repo_root),
        "--state-dir",
        str(state_dir),
        SEAT_CREDENTIAL_EXEC_COMMAND,
        "--cell",
        cell_id,
        "--grant",
        grant_id,
        "--launch",
        launch_id,
        "--",
    )
    if parse_seat_credential_prefix((*prefix, "claude")) is None:
        raise ValueError("the seat credential wrapper cannot be composed")
    return prefix


def managed_credential_prefix_length(tokens: Sequence[str]) -> int | None:
    """The length of the closed seat-credential wrapper (INFRA-587) at
    the start of ``tokens``, or ``None``."""

    parsed = parse_seat_credential_prefix(tokens)
    return None if parsed is None else parsed.length


def apply_seat_credential(
    tokens: Sequence[str], wrapper: Sequence[str] | None
) -> tuple[str, ...] | None:
    """``tokens`` (a launch AFTER any managed ``env`` prefix) behind the
    cell's seat-credential ``wrapper`` (INFRA-587), for a relaunch that
    reuses a stored command.

    No wrapper (no grant): ``tokens`` unchanged. Behind a stored wrapper
    for the SAME state dir and cell: that wrapper is replaced by
    ``wrapper``, the freshly composed one (the current grant's event id
    and the current runtime's interpreter). Behind a wrapper for another
    state dir or cell: ``None`` -- the caller refuses rather than guess
    which cell's grant applies. Otherwise ``wrapper`` is prepended."""

    tokens = tuple(tokens)
    if not wrapper:
        return tokens
    wrapper = tuple(wrapper)
    stored = parse_seat_credential_prefix(tokens)
    if stored is not None:
        fresh = parse_seat_credential_prefix((*wrapper, "claude"))
        if fresh is None or (stored.state_dir, stored.cell_id) != (
            fresh.state_dir,
            fresh.cell_id,
        ):
            return None
        tokens = tokens[stored.length :]
    if not tokens:
        # Every caller's ``wrapper`` was composed (and validated) by
        # ``seat_credential_prefix``; the only fact this call still adds
        # is that something follows the wrapper to wrap.
        return None
    return (*wrapper, *tokens)


def managed_claude_argv(tokens: Sequence[str]) -> tuple[str, ...] | None:
    """Claude argv from a direct launch or the exact code-owned route wrapper.

    This only parses the closed grammar. Restore additionally proves the
    wrapper's state directory, selected profile and resolved executable.

    INFRA-587: a leading seat-credential wrapper is stripped first; what
    it wraps is parsed by exactly the same rules.
    """
    if not tokens:
        return None
    credential = managed_credential_prefix_length(tokens)
    if credential is not None:
        return managed_claude_argv(tokens[credential:])
    if Path(tokens[0]).name == "claude":
        return tuple(tokens)
    length = managed_route_prefix_length(tokens)
    return None if length is None else ("claude", *tokens[length:])


# How long the adapter waits for a layout-created workspace to report
# both panes in the structured listing before failing closed.
_PANE_POLL_ATTEMPTS = 10
_PANE_POLL_DELAY_SECONDS = 0.5


class CmuxError(RuntimeError):
    """Base failure talking to cmux; messages never carry command output."""


class CmuxAccessDenied(CmuxError):
    """The socket rejected the caller; every operation fails closed."""


class CmuxUnavailable(CmuxError):
    """cmux could not be reached or the command did not complete."""


class CmuxProtocolError(CmuxError):
    """cmux answered without the typed identities the caller requires."""


@dataclass(frozen=True, slots=True)
class CmuxSurfaceRef:
    """One exact cmux surface identity: workspace UUID plus surface UUID."""

    workspace_uuid: str
    surface_uuid: str


@dataclass(frozen=True, slots=True)
class CmuxSurfaceProcesses:
    """Process metadata for one surface, from cmux's structured listing.

    ``process_names`` and ``process_ids`` are parallel, in tree order:
    the surface's attributed process names and their PIDs (macOS
    process accounting via ``top --json``, whose process nodes carry
    ``name``/``pid``/``ppid``) — exact identities only, never screen
    content or command output. The PIDs give every consumer a stable
    surface-scoped process identity, so argv lineage can be correlated
    strictly to THIS surface's processes and their descendants instead
    of anything else on the host (Sol L1). A node cmux reports without
    a usable pid carries ``0`` and is ignored by correlation.
    """

    pane_uuid: str
    surface_uuid: str
    process_names: tuple[str, ...]
    process_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class CmuxSurfaceKind:
    """One surface's TYPE and (for a browser) URL, from cmux's own
    structured listing (INFRA-341 characterization: ``top --processes
    --json``'s per-surface ``type``/``url`` fields) -- never terminal
    screen content. ``kind`` is ``"terminal"``, ``"browser"``, or
    ``"other"`` for anything cmux reports that is neither."""

    pane_uuid: str
    surface_uuid: str
    kind: str
    url: str | None


@dataclass(frozen=True, slots=True)
class CmuxWorkspaceGroup:
    """One cmux workspace group (project folder), from ``workspace-group
    list --json`` (INFRA-459). ``ref`` and every entry of
    ``member_workspace_refs``/``anchor_workspace_ref`` are cmux's own
    opaque identity strings -- never parsed or reformatted, only ever
    compared for exact equality -- so this stays correct whatever shape
    cmux gives them (a short numeric ref, a UUID, or anything else) as
    long as it is internally consistent from one call to the next.
    ``name`` is the operator-visible folder name (``"agent-orchestration"``,
    ``"pr2-reboot"``) group placement matches against, by EXACT string
    equality, never a prefix or substring."""

    name: str
    ref: str
    anchor_workspace_ref: str | None
    member_workspace_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PaneInputToken:
    """Proof that the holder exclusively owns ``ref``'s pane input for
    the interval between :meth:`PaneInputOwnership.acquire` and
    :meth:`PaneInputOwnership.release` (Sol correction f53b8ff7 packet
    2). ``token_id`` identifies the one grant; ``ref`` is the exact pane
    it covers -- ``CmuxCliAdapter.send_adoption_probe_if_empty`` refuses
    a token for any other pane before any subprocess exists."""

    ref: CmuxSurfaceRef
    token_id: str


class PaneInputOwnership(Protocol):
    """An exclusive pane-input ownership mechanism: while a token is
    held, no operator keystroke or paste can reach the pane's composer,
    so a read-then-send over two cmux round trips cannot interleave
    with operator input.

    Sol correction f53b8ff7 packet 2: this is the ONLY thing that can
    make ``send_adoption_probe_if_empty`` safe, and the production cmux
    boundary (this module's ``CmuxCliAdapter``) does NOT implement it --
    cmux exposes no input lock and no compare-and-send verb (see the
    module docstring for the verified verb list). No production
    composition wires one; ``cmux_surfaces.CmuxAdoptionBarrier`` built
    without one never sends the probe and answers ``probe_unavailable``.
    A future implementation must exclude operator input for the WHOLE
    acquire..release interval at the terminal boundary, not merely
    record a claim.
    """

    async def acquire(self, ref: CmuxSurfaceRef) -> PaneInputToken | None:
        """Exclusively own ``ref``'s pane input, or ``None`` when
        ownership cannot be granted (the caller then never sends)."""
        ...

    async def release(self, token: PaneInputToken) -> None:
        """Give the pane input back. Idempotent."""
        ...


#: What ``send_adoption_probe_if_empty`` answers: ``"sent"`` (the probe
#: and its Return reached cmux under the ownership token),
#: ``"draft_present"`` (its own recheck found a staged operator draft;
#: nothing was sent) or ``"probe_unavailable"`` (no ownership token was
#: held; nothing was read or sent -- the fail-closed default).
ProbeSendResult = Literal["sent", "draft_present", "probe_unavailable"]


class CmuxControlPort(Protocol):
    """Metadata-only cmux operations consumed by orchestration services."""

    async def ping(self) -> None: ...

    async def create_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        command: str | None = None,
        env: Mapping[str, str] | None = None,
        resolve_marker: str | None = None,
    ) -> CmuxSurfaceRef: ...

    async def live_workspace_uuids(self) -> frozenset[str]: ...

    async def find_workspace_uuids(
        self, *, title_marker: str
    ) -> frozenset[str]: ...

    async def workspace_titles(self) -> Mapping[str, str]: ...

    async def workspace_surface_uuids(
        self, workspace_uuid: str
    ) -> frozenset[str]: ...

    async def surface_alive(self, ref: CmuxSurfaceRef) -> bool: ...

    async def create_two_pane_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        upper_command: str,
        lower_command: str,
        env: Mapping[str, str] | None = None,
        resolve_marker: str | None = None,
    ) -> tuple[CmuxSurfaceRef, CmuxSurfaceRef]: ...

    async def create_console_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        console_url: str,
        lower_command: str,
        env: Mapping[str, str] | None = None,
        resolve_marker: str | None = None,
    ) -> tuple[CmuxSurfaceRef, CmuxSurfaceRef]: ...

    async def open_console_surface(
        self,
        workspace_uuid: str,
        *,
        console_url: str,
        direction: str = "left",
    ) -> CmuxSurfaceRef: ...

    async def workspace_surfaces(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceKind, ...]: ...

    async def close_surface(self, ref: CmuxSurfaceRef) -> None: ...

    async def respawn_surface(
        self, ref: CmuxSurfaceRef, command: str
    ) -> None: ...

    async def workspace_processes(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceProcesses, ...]: ...

    async def close_workspace(self, workspace_uuid: str) -> None: ...

    async def rename_workspace(
        self, workspace_uuid: str, title: str
    ) -> None: ...

    async def workspace_groups(self) -> tuple[CmuxWorkspaceGroup, ...]: ...

    # INFRA-459 (coordinator correction, live-CLI check): ``group`` is
    # the group's own ``ref`` (from :meth:`workspace_groups`), never a
    # bare name -- ``new-workspace --group`` documents accepting an
    # ``id|ref``, and a NAME is not proven accepted here either, so a
    # caller always resolves the name to its ref first.
    async def add_workspace_to_group(
        self, workspace_uuid: str, group: str
    ) -> None: ...

    async def set_surface_resume(
        self, ref: CmuxSurfaceRef, command: str
    ) -> None: ...

    async def set_status(
        self, workspace_uuid: str, key: str, value: str
    ) -> None: ...

    async def set_progress(
        self, workspace_uuid: str, fraction: float, label: str
    ) -> None: ...

    async def notify(
        self, workspace_uuid: str, title: str, body: str
    ) -> None: ...

    async def focus_workspace(self, workspace_uuid: str) -> None: ...

    async def set_hibernation(self, enabled: bool) -> None: ...

    async def deliver_intake_envelope(
        self, ref: CmuxSurfaceRef, envelope: str
    ) -> None: ...

    async def read_screen(
        self, ref: CmuxSurfaceRef, *, lines: int = 60
    ) -> str: ...

    async def confirm_channel_dialog(self, ref: CmuxSurfaceRef) -> None: ...

    async def send_adoption_probe(self, ref: CmuxSurfaceRef, nonce: str) -> None: ...

    async def send_adoption_probe_if_empty(
        self,
        ref: CmuxSurfaceRef,
        nonce: str,
        *,
        ownership: PaneInputToken | None,
        lines: int = 40,
    ) -> ProbeSendResult: ...


ProcessFactory = Callable[..., "asyncio.Future[asyncio.subprocess.Process]"]


class CmuxCliAdapter:
    """Drive the bundled cmux CLI through argv lists and typed results.

    The socket password is resolved lazily per call from ``password_source``
    (a Keychain-backed callable) and injected only as the
    ``CMUX_SOCKET_PASSWORD`` environment variable. A process started inside
    cmux needs no password; outside cmux a missing or wrong password
    surfaces as :class:`CmuxAccessDenied` and the caller fails closed.
    Exceptions never include argv, environment, or command output.
    """

    def __init__(
        self,
        argv_base: Sequence[str],
        *,
        process_factory: ProcessFactory = asyncio.create_subprocess_exec,
        timeout_seconds: float = 20.0,
        base_env: Mapping[str, str] | None = None,
        password_source: Callable[[], str | None] | None = None,
    ) -> None:
        if not argv_base:
            raise ValueError("cmux adapter requires the CLI command")
        if timeout_seconds <= 0:
            raise ValueError("cmux adapter timeout must be positive")
        self._argv_base = tuple(str(part) for part in argv_base)
        self._process_factory = process_factory
        self._timeout_seconds = timeout_seconds
        self._base_env = dict(base_env or {})
        self._password_source = password_source

    async def ping(self) -> None:
        await self._run("ping")

    async def create_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        command: str | None = None,
        env: Mapping[str, str] | None = None,
        resolve_marker: str | None = None,
    ) -> CmuxSurfaceRef:
        arguments = [
            "new-workspace",
            "--name",
            title,
            "--cwd",
            str(cwd),
            "--focus",
            "false",
        ]
        if command is not None:
            arguments.extend(["--command", command])
        for key, value in sorted((env or {}).items()):
            arguments.extend(["--env", f"{key}={value}"])
        created = await self._run(*arguments)
        workspace_uuid = _first_uuid(created)
        if workspace_uuid is None:
            workspace_uuid = await self._resolve_short_ack(
                created, resolve_marker
            )
        listed = await self._run(
            "list-pane-surfaces", "--workspace", workspace_uuid
        )
        surface_uuid = next(
            (
                found
                for found in _UUID_PATTERN.findall(listed)
                if found.lower() != workspace_uuid.lower()
            ),
            None,
        )
        if surface_uuid is None:
            raise CmuxProtocolError(
                "cmux did not return a surface identity"
            )
        return CmuxSurfaceRef(
            workspace_uuid=workspace_uuid, surface_uuid=surface_uuid
        )

    async def _resolve_short_ack(
        self, output: str, resolve_marker: str | None
    ) -> str:
        """Resolve a short mutation acknowledgement to exactly one UUID.

        Only the exact ``OK workspace:<n>`` shape is accepted, and only
        as an intermediate response: the workspace identity itself comes
        from the metadata listing through the caller's durable
        activation marker — never from cwd, generic titles, list
        position, substrings, or the focused workspace — and zero or
        multiple exact marker matches fail closed. No terminal screen
        content is ever read.
        """

        if not _SHORT_WORKSPACE_ACK.fullmatch(output.strip()):
            raise CmuxProtocolError(
                "cmux did not return a workspace identity"
            )
        if not resolve_marker:
            raise CmuxProtocolError(
                "cmux returned a short mutation acknowledgement and no "
                "durable marker was provided to resolve it"
            )
        matches = await self.find_workspace_uuids(
            title_marker=resolve_marker
        )
        if len(matches) != 1:
            raise CmuxProtocolError(
                f"the short acknowledgement resolved to {len(matches)} "
                "durable marker matches; exactly one is required"
            )
        return next(iter(matches))

    async def live_workspace_uuids(self) -> frozenset[str]:
        output = await self._run("list-workspaces")
        return frozenset(_UUID_PATTERN.findall(output))

    async def workspace_title(self, workspace_uuid: str) -> str | None:
        """The exact, untouched title text cmux currently records for
        one live workspace, or ``None`` when it is not present in the
        live listing.

        INFRA-287 correction (Reviewer packet 1 of correction
        d708e19c): reads the SAME ``list-workspaces`` metadata listing
        ``find_workspace_uuids``/``live_workspace_uuids`` already use —
        never screen content — but returns the full title string
        (whitespace-trimmed) for exact-equality comparison rather than
        a whitespace-delimited-boundary substring match. A substring
        match cannot distinguish a genuinely unchanged title from a
        title-only change that happens to be a suffix/prefix of the
        prior one sharing a whitespace boundary (e.g. "Harness
        Architecture Coordinator" -> "Coordinator"); exact string
        equality against this method's return value is immune to that.
        """

        output = await self._run("list-workspaces")
        target = workspace_uuid.lower()
        for line in output.splitlines():
            match = _UUID_PATTERN.search(line)
            if match is None or match.group(0).lower() != target:
                continue
            title = line[match.end() :].strip()
            if line[:match.start()].strip() == "*":
                title = title.removesuffix("  [selected]")
            return title
        return None

    async def workspace_titles(self) -> Mapping[str, str]:
        """The exact, trimmed title cmux currently records for EVERY
        live workspace, keyed by workspace UUID.

        INFRA-303 (operator correction, duplicate role replacement):
        reads the SAME ``list-workspaces`` metadata listing
        :meth:`workspace_title` reads -- one listing call for every
        live workspace, rather than one call per candidate UUID -- so
        a caller correlating many workspaces against a title (recovering
        the authoritative prior Builder seat) never pays for a listing
        per candidate. Selection/whitespace handling matches
        :meth:`workspace_title` exactly.
        """

        output = await self._run("list-workspaces")
        titles: dict[str, str] = {}
        for line in output.splitlines():
            match = _UUID_PATTERN.search(line)
            if match is None:
                continue
            title = line[match.end() :].strip()
            if line[: match.start()].strip() == "*":
                title = title.removesuffix("  [selected]")
            titles[match.group(0)] = title
        return titles

    async def workspace_surface_uuids(
        self, workspace_uuid: str
    ) -> frozenset[str]:
        """The live pane surface UUIDs of one workspace.

        Reads the same ``list-pane-surfaces`` metadata listing
        :meth:`surface_alive` and :meth:`create_workspace` already use,
        excluding the workspace UUID itself (cmux's listing echoes it
        alongside its surfaces).
        """

        listed = await self._run(
            "list-pane-surfaces", "--workspace", workspace_uuid
        )
        return frozenset(
            found
            for found in _UUID_PATTERN.findall(listed)
            if found.lower() != workspace_uuid.lower()
        )

    async def find_workspace_uuids(
        self, *, title_marker: str
    ) -> frozenset[str]:
        """Live workspaces whose title carries a caller-generated marker.

        This reads the workspace metadata listing only — never screen
        content — and exists solely so an interrupted activation can be
        correlated back to the exact workspace its write-ahead intent
        created. The marker matches only as an exact whitespace-delimited
        token: superstrings and markers embedded in longer tokens are
        different identities and never match. Every exact duplicate is
        reported, so ambiguous ownership is the caller's to refuse — the
        adapter never picks one arbitrarily.
        """

        if not title_marker.strip():
            raise ValueError("cmux workspace search requires a marker")
        pattern = re.compile(rf"(?<!\S){re.escape(title_marker)}(?!\S)")
        output = await self._run("list-workspaces")
        found: set[str] = set()
        for line in output.splitlines():
            if pattern.search(line) is None:
                continue
            workspace_uuid = _first_uuid(line)
            if workspace_uuid is not None:
                found.add(workspace_uuid)
        return frozenset(found)

    async def surface_alive(self, ref: CmuxSurfaceRef) -> bool:
        if ref.workspace_uuid not in await self.live_workspace_uuids():
            return False
        listed = await self._run(
            "list-pane-surfaces", "--workspace", ref.workspace_uuid
        )
        return ref.surface_uuid in set(_UUID_PATTERN.findall(listed))

    async def create_two_pane_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        upper_command: str,
        lower_command: str,
        env: Mapping[str, str] | None = None,
        resolve_marker: str | None = None,
    ) -> tuple[CmuxSurfaceRef, CmuxSurfaceRef]:
        """Create one workspace with two side-by-side terminal panes,
        each eagerly running its validated command.

        Characterized live against cmux 0.64.22: a pane added to an
        unfocused workspace with ``new-split``/``new-pane`` never
        materializes its terminal ("Surface is not a terminal"), while
        layout surfaces created through ``new-workspace --layout``
        spawn real ttys and their commands immediately, focused or
        not. The layout JSON is a fixed horizontal two-terminal
        template built here — only the two bounded single-line
        commands are caller data, validated before any subprocess
        exists — so no caller can express a different geometry or
        surface type. The workspace identity resolves like
        :meth:`create_workspace` (UUID or short-ack via the durable
        marker); both pane/surface identities come from the structured
        process listing, which must report exactly two panes (upper
        first, matching layout child order) within a bounded readiness
        window.
        """

        for command in (upper_command, lower_command):
            validate_respawn_command(command, what="a pane command")
        layout = json.dumps(
            {
                "direction": "horizontal",
                "split": 0.38,
                "children": [
                    {
                        "pane": {
                            "surfaces": [
                                {
                                    "type": "terminal",
                                    "command": upper_command,
                                }
                            ]
                        }
                    },
                    {
                        "pane": {
                            "surfaces": [
                                {
                                    "type": "terminal",
                                    "command": lower_command,
                                }
                            ]
                        }
                    },
                ],
            }
        )
        arguments = [
            "new-workspace",
            "--name",
            title,
            "--cwd",
            str(cwd),
            "--focus",
            "false",
            "--layout",
            layout,
        ]
        for key, value in sorted((env or {}).items()):
            arguments.extend(["--env", f"{key}={value}"])
        created = await self._run(*arguments)
        workspace_uuid = _first_uuid(created)
        if workspace_uuid is None:
            workspace_uuid = await self._resolve_short_ack(
                created, resolve_marker
            )
        rows: tuple[CmuxSurfaceProcesses, ...] = ()
        for attempt in range(_PANE_POLL_ATTEMPTS):
            rows = await self.workspace_processes(workspace_uuid)
            if len(rows) == 2:
                break
            if attempt + 1 < _PANE_POLL_ATTEMPTS:
                await asyncio.sleep(_PANE_POLL_DELAY_SECONDS)
        if (
            len(rows) != 2
            or not rows[0].surface_uuid
            or not rows[1].surface_uuid
            or rows[0].pane_uuid.lower() == rows[1].pane_uuid.lower()
        ):
            raise CmuxProtocolError(
                "the layout create did not yield two side-by-side panes "
                "with typed identities"
            )
        return (
            CmuxSurfaceRef(
                workspace_uuid=workspace_uuid,
                surface_uuid=rows[0].surface_uuid,
            ),
            CmuxSurfaceRef(
                workspace_uuid=workspace_uuid,
                surface_uuid=rows[1].surface_uuid,
            ),
        )

    async def create_console_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        console_url: str,
        lower_command: str,
        env: Mapping[str, str] | None = None,
        resolve_marker: str | None = None,
    ) -> tuple[CmuxSurfaceRef, CmuxSurfaceRef]:
        """Create one workspace with a console BROWSER pane beside the
        coordinator's terminal pane, both eagerly materialized.

        INFRA-341 characterization (live, cmux 0.64.x): unlike a
        terminal pane added by ``new-pane``/``new-split`` to an
        unfocused workspace, ``new-workspace --layout`` accepts a
        ``{"type": "browser", "url": ...}`` layout surface directly —
        it materializes immediately (a live WebKit content process),
        focused or not — so this is the same single eager-create call
        :meth:`create_two_pane_workspace` uses, with the upper
        terminal child replaced by a browser child. The layout JSON is
        a fixed horizontal two-surface template built here — only the
        bounded console URL and the one bounded lower-pane command are
        caller data, both validated before any subprocess exists.
        """

        validate_respawn_command(lower_command, what="a pane command")
        validate_console_url(console_url)
        layout = json.dumps(
            {
                "direction": "horizontal",
                "split": 0.38,
                "children": [
                    {
                        "pane": {
                            "surfaces": [
                                {"type": "browser", "url": console_url}
                            ]
                        }
                    },
                    {
                        "pane": {
                            "surfaces": [
                                {
                                    "type": "terminal",
                                    "command": lower_command,
                                }
                            ]
                        }
                    },
                ],
            }
        )
        arguments = [
            "new-workspace",
            "--name",
            title,
            "--cwd",
            str(cwd),
            "--focus",
            "false",
            "--layout",
            layout,
        ]
        for key, value in sorted((env or {}).items()):
            arguments.extend(["--env", f"{key}={value}"])
        created = await self._run(*arguments)
        workspace_uuid = _first_uuid(created)
        if workspace_uuid is None:
            workspace_uuid = await self._resolve_short_ack(
                created, resolve_marker
            )
        kinds: tuple[CmuxSurfaceKind, ...] = ()
        for attempt in range(_PANE_POLL_ATTEMPTS):
            kinds = await self.workspace_surfaces(workspace_uuid)
            if len(kinds) == 2:
                break
            if attempt + 1 < _PANE_POLL_ATTEMPTS:
                await asyncio.sleep(_PANE_POLL_DELAY_SECONDS)
        console = next(
            (row for row in kinds if row.kind == "browser"), None
        )
        lower = next(
            (row for row in kinds if row.kind == "terminal"), None
        )
        if (
            len(kinds) != 2
            or console is None
            or lower is None
            or not console.surface_uuid
            or not lower.surface_uuid
            or console.pane_uuid.lower() == lower.pane_uuid.lower()
        ):
            raise CmuxProtocolError(
                "the layout create did not yield a console browser pane "
                "and a coordinator terminal pane with typed identities"
            )
        return (
            CmuxSurfaceRef(
                workspace_uuid=workspace_uuid,
                surface_uuid=console.surface_uuid,
            ),
            CmuxSurfaceRef(
                workspace_uuid=workspace_uuid,
                surface_uuid=lower.surface_uuid,
            ),
        )

    async def open_console_surface(
        self,
        workspace_uuid: str,
        *,
        console_url: str,
        direction: str = "left",
    ) -> CmuxSurfaceRef:
        """Add a console browser pane into an EXISTING workspace.

        Used for recovery: the console pane is missing (an operator
        closed it) or is being migrated from a legacy terminal. The
        new surface identity is resolved from the structured listing
        AFTER the call — never trusted from the mutation's own ack
        text — by finding a browser surface at ``console_url``'s
        origin that was not present before the call, so a caller can
        never be handed the wrong (pre-existing) surface.
        """

        validate_console_url(console_url)
        before = {
            row.surface_uuid.lower()
            for row in await self.workspace_surfaces(workspace_uuid)
        }
        await self._run(
            "new-pane",
            "--type",
            "browser",
            "--url",
            console_url,
            "--direction",
            direction,
            "--workspace",
            workspace_uuid,
            "--focus",
            "false",
        )
        after: tuple[CmuxSurfaceKind, ...] = ()
        for attempt in range(_PANE_POLL_ATTEMPTS):
            after = await self.workspace_surfaces(workspace_uuid)
            if any(
                row.kind == "browser"
                and row.surface_uuid.lower() not in before
                for row in after
            ):
                break
            if attempt + 1 < _PANE_POLL_ATTEMPTS:
                await asyncio.sleep(_PANE_POLL_DELAY_SECONDS)
        new_surface = next(
            (
                row
                for row in after
                if row.kind == "browser"
                and row.surface_uuid.lower() not in before
            ),
            None,
        )
        if new_surface is None:
            raise CmuxProtocolError(
                "cmux did not materialize a new console browser surface"
            )
        return CmuxSurfaceRef(
            workspace_uuid=workspace_uuid,
            surface_uuid=new_surface.surface_uuid,
        )

    async def workspace_surfaces(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceKind, ...]:
        """Typed pane/surface kind and URL for one workspace.

        Speaks the SAME ``top --processes --json`` listing
        :meth:`workspace_processes` reads (characterized live: its
        per-surface objects carry ``type`` -- ``"terminal"``/
        ``"browser"`` -- and, for a browser surface, its current
        ``url``) so no separate allow-listed command is needed. Never
        terminal screen content.
        """

        output = await self._run(
            "top",
            "--workspace",
            workspace_uuid,
            "--processes",
            "--json",
        )
        try:
            document = json.loads(output)
        except json.JSONDecodeError:
            raise CmuxProtocolError(
                "cmux top did not return structured surface metadata"
            ) from None
        rows: list[CmuxSurfaceKind] = []
        windows = document.get("windows")
        for window in windows if isinstance(windows, list) else []:
            for workspace in window.get("workspaces") or []:
                identity = str(workspace.get("id", ""))
                if identity.lower() != workspace_uuid.lower():
                    continue
                for pane in workspace.get("panes") or []:
                    for surface in pane.get("surfaces") or []:
                        raw_type = surface.get("type")
                        kind = (
                            raw_type
                            if raw_type in ("terminal", "browser")
                            else "other"
                        )
                        url = surface.get("url")
                        rows.append(
                            CmuxSurfaceKind(
                                pane_uuid=str(pane.get("id", "")),
                                surface_uuid=str(surface.get("id", "")),
                                kind=kind,
                                url=(
                                    url if isinstance(url, str) else None
                                ),
                            )
                        )
        return tuple(rows)

    async def close_surface(self, ref: CmuxSurfaceRef) -> None:
        await self._run(
            "close-surface",
            "--workspace",
            ref.workspace_uuid,
            "--surface",
            ref.surface_uuid,
        )

    async def respawn_surface(
        self, ref: CmuxSurfaceRef, command: str
    ) -> None:
        """Start one validated command in one exact existing surface.

        ``respawn-pane --command`` is the CLI's sanctioned way to hand
        a surface's shell a command — the same trust level as
        ``new-workspace --command``, which the vocabulary already
        speaks. The command must be a single bounded printable-ASCII
        line (no newlines or control characters), validated before any
        subprocess exists, so exactly one caller-validated command and
        nothing else reaches the terminal.
        """

        validate_respawn_command(command, what="a respawn command")
        await self._run(
            "respawn-pane",
            "--workspace",
            ref.workspace_uuid,
            "--surface",
            ref.surface_uuid,
            "--command",
            command,
        )

    async def workspace_processes(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceProcesses, ...]:
        """Typed pane/surface/process metadata for one workspace.

        Speaks ``top --processes --json`` (characterized against cmux
        0.64.22: windows → workspaces → panes → surfaces → process
        trees with names and pids) and returns only typed identities
        and process names. This is metadata from macOS process
        accounting — never terminal screen content.
        """

        output = await self._run(
            "top",
            "--workspace",
            workspace_uuid,
            "--processes",
            "--json",
        )
        try:
            document = json.loads(output)
        except json.JSONDecodeError:
            raise CmuxProtocolError(
                "cmux top did not return structured process metadata"
            ) from None
        rows: list[CmuxSurfaceProcesses] = []
        windows = document.get("windows")
        for window in windows if isinstance(windows, list) else []:
            for workspace in window.get("workspaces") or []:
                identity = str(workspace.get("id", ""))
                if identity.lower() != workspace_uuid.lower():
                    continue
                for pane in workspace.get("panes") or []:
                    for surface in pane.get("surfaces") or []:
                        names, pids = _process_entries(
                            surface.get("processes")
                        )
                        rows.append(
                            CmuxSurfaceProcesses(
                                pane_uuid=str(pane.get("id", "")),
                                surface_uuid=str(surface.get("id", "")),
                                process_names=names,
                                process_ids=pids,
                            )
                        )
        return tuple(rows)

    async def close_workspace(self, workspace_uuid: str) -> None:
        await self._run("close-workspace", "--workspace", workspace_uuid)

    async def rename_workspace(
        self, workspace_uuid: str, title: str
    ) -> None:
        await self._run(
            "rename-workspace", "--workspace", workspace_uuid, title
        )

    async def workspace_groups(self) -> tuple[CmuxWorkspaceGroup, ...]:
        """Every cmux workspace group (project folder), read-only.

        INFRA-459 (coordinator's live, read-only characterization):
        ``cmux workspace-group list --json`` returns
        ``{"groups": [{"name": ..., "ref": ..., "anchor_workspace_ref":
        ..., "member_workspace_refs": [...]}, ...], "window_ref": ...}``.
        Every field but ``groups`` itself is read as an OPAQUE identity
        string -- never parsed, reformatted, or assumed to be any
        particular shape (a short numeric ref, a UUID, or anything
        else cmux emits under this adapter's own ``--id-format uuids``)
        -- so a caller compares them only for exact equality. A
        response that does not carry this exact shape fails closed as
        :class:`CmuxProtocolError` rather than silently returning an
        empty or partial listing.
        """

        output = await self._run("workspace-group", "list", "--json")
        try:
            payload = json.loads(output)
        except json.JSONDecodeError as error:
            raise CmuxProtocolError(
                "cmux workspace-group listing was not valid JSON"
            ) from error
        if not isinstance(payload, dict):
            raise CmuxProtocolError("cmux workspace-group listing was not an object")
        groups = payload.get("groups")
        if not isinstance(groups, list):
            raise CmuxProtocolError(
                "cmux workspace-group listing carried no 'groups' array"
            )
        parsed: list[CmuxWorkspaceGroup] = []
        for entry in groups:
            if not isinstance(entry, dict):
                raise CmuxProtocolError(
                    "cmux workspace-group listing carried a non-object group"
                )
            name = entry.get("name")
            ref = entry.get("ref")
            if not isinstance(name, str) or not isinstance(ref, str):
                raise CmuxProtocolError(
                    "cmux workspace-group entry is missing its name or ref"
                )
            anchor = entry.get("anchor_workspace_ref")
            if anchor is not None and not isinstance(anchor, str):
                raise CmuxProtocolError(
                    "cmux workspace-group entry carried a malformed anchor ref"
                )
            members = entry.get("member_workspace_refs")
            if members is None:
                members = []
            if not isinstance(members, list) or not all(
                isinstance(member, str) for member in members
            ):
                raise CmuxProtocolError(
                    "cmux workspace-group entry carried a malformed member list"
                )
            parsed.append(
                CmuxWorkspaceGroup(
                    name=name,
                    ref=ref,
                    anchor_workspace_ref=anchor,
                    member_workspace_refs=tuple(members),
                )
            )
        return tuple(parsed)

    async def add_workspace_to_group(
        self, workspace_uuid: str, group: str
    ) -> None:
        """Place one workspace inside one cmux workspace group by REF.

        INFRA-459 (operator correction, "[SHORT] Role inside the
        project folder"; coordinator's live, read-only characterization):
        ``cmux workspace-group add --group <group> --workspace <ws>``
        exists on the real CLI. ``group`` here is a group's ``ref``
        (from :meth:`workspace_groups`) -- ``new-workspace --group``
        documents accepting an ``id|ref``, and a bare NAME is not
        proven accepted by ``add`` either, so every caller resolves the
        name to its ref first (:func:`cmux_surfaces._join_project_group`)
        rather than this adapter guessing.
        """

        await self._run(
            "workspace-group",
            "add",
            "--group",
            group,
            "--workspace",
            workspace_uuid,
        )

    async def set_surface_resume(
        self, ref: CmuxSurfaceRef, command: str
    ) -> None:
        """Store one validated command as a surface's resume command.

        Reviewer correction (5c86b7d6 packet 3): validated the same
        way ``respawn_surface`` validates its own command -- one
        bounded printable-ASCII line -- so this port-level check and
        ``lead_restart._validate_resume_command``'s stricter grammar
        check can never drift apart on the shared ``_RESPAWN_COMMAND``
        bound. This bound already accepts the managed env-prefixed
        shape unchanged (it is still one bounded printable-ASCII
        line); nothing here needs to know about that grammar
        specifically.
        """

        validate_respawn_command(command, what="a resume command")
        await self._run(
            "surface",
            "resume",
            "set",
            "--workspace",
            ref.workspace_uuid,
            "--surface",
            ref.surface_uuid,
            command,
        )

    async def set_status(
        self, workspace_uuid: str, key: str, value: str
    ) -> None:
        await self._run(
            "set-status", key, value, "--workspace", workspace_uuid
        )

    async def set_progress(
        self, workspace_uuid: str, fraction: float, label: str
    ) -> None:
        await self._run(
            "set-progress",
            f"{min(max(fraction, 0.0), 1.0):.2f}",
            "--label",
            label,
            "--workspace",
            workspace_uuid,
        )

    async def notify(
        self, workspace_uuid: str, title: str, body: str
    ) -> None:
        await self._run(
            "notify",
            "--title",
            title,
            "--body",
            body,
            "--workspace",
            workspace_uuid,
        )

    async def focus_workspace(self, workspace_uuid: str) -> None:
        await self._run("select-workspace", "--workspace", workspace_uuid)

    async def set_hibernation(self, enabled: bool) -> None:
        await self._run("agent-hibernation", "on" if enabled else "off")

    async def _run(self, command: str, *arguments: str) -> str:
        if command not in _ALLOWED_COMMANDS:
            raise ValueError(f"cmux command is not allow-listed: {command}")
        return await self._execute(command, *arguments)

    async def deliver_intake_envelope(
        self, ref: CmuxSurfaceRef, envelope: str
    ) -> None:
        """Submit one bounded wake signal to one exact surface.

        The single ``send`` operation carries the envelope and its
        Return (the trailing newline) together, addressed to the exact
        validated workspace and surface. Only the closed signal grammar
        — one allowed kind, one 32-hex durable packet id, one trailing
        newline — is accepted; anything else is refused before any
        subprocess exists. Raw ``send``/``send-key`` remain rejected by
        the general vocabulary, so no other text can ever reach a
        terminal. The target surface is never focused and no screen
        content is read.
        """

        if INTAKE_SIGNAL_PATTERN.fullmatch(envelope) is None:
            raise ValueError(
                "only the closed intake signal grammar may be submitted"
            )
        await self._spawn(
            (
                *self._argv_base,
                "send",
                "--workspace",
                ref.workspace_uuid,
                "--surface",
                ref.surface_uuid,
                envelope,
            )
        )

    async def read_screen(
        self, ref: CmuxSurfaceRef, *, lines: int = 60
    ) -> str:
        """Return the pane's current visible text for one exact surface.

        This is read-only and exists solely so the channel-trust gate
        (INFRA-197 v5.1 amendment) can verify the exact development-
        channel confirmation prompt is on screen before anything is
        pressed. It never focuses the surface and never types or sends
        anything. ``lines`` must be a positive int no greater than 2000
        and is validated before any subprocess is started.
        """

        if lines <= 0 or lines > 2000:
            raise ValueError(
                "cmux read-screen line count must be a positive int no "
                "greater than 2000"
            )
        return await self._spawn(
            (
                *self._argv_base,
                "read-screen",
                "--workspace",
                ref.workspace_uuid,
                "--surface",
                ref.surface_uuid,
                "--lines",
                str(lines),
            )
        )

    async def confirm_channel_dialog(self, ref: CmuxSurfaceRef) -> None:
        """Send exactly one Enter keypress to one exact surface.

        This is the single, non-parameterizable keypress the channel-
        trust gate may send after an exact-build match, under operator
        decision infra-197-trusted-channel-auto-approval-20260830-v1:
        the key is a fixed literal inside this method, never a
        parameter, so no caller can express any other key or any text
        through it. The general ``send``/``send-key`` vocabulary stays
        rejected by the allow-listed command surface (:meth:`_run`);
        this bounded, fixed-shape operation is the sole exception, and
        it addresses only the exact workspace/surface given.
        """

        await self._spawn(
            (
                *self._argv_base,
                "send-key",
                "--workspace",
                ref.workspace_uuid,
                "--surface",
                ref.surface_uuid,
                "enter",
            )
        )

    async def send_adoption_probe(self, ref: CmuxSurfaceRef, nonce: str) -> None:
        """Send the one bounded, per-call adoption-probe line.

        INFRA-370 follow-up to ``cmux_surfaces.CmuxAdoptionBarrier.
        bounded_inference``, which until this method existed could only
        read the pane and so could positively identify a still-capped
        seat but never positively confirm a healthy one. The probe text
        is ``adoption_probe_text(nonce)``: every word but ``nonce`` is a
        fixed literal, and ``nonce`` itself is validated (raises
        ``ValueError`` before any subprocess exists) against
        ``ADOPTION_PROBE_NONCE_PATTERN`` -- the ONLY variable this
        method's signature can express, so no caller can inject
        arbitrary text through it (mirrors :meth:`confirm_channel_dialog`'s
        own precedent of exactly one fixed action, extended here by
        exactly one bounded, validated parameter so the caller can
        correlate its own probe with its own reply). It reaches the
        terminal the same way ``deliver_intake_envelope`` does — one
        ``send`` operation whose single text argument carries the probe
        line and its trailing Return together — addressed to exactly
        the given workspace/surface. The general ``send``/``send-key``
        vocabulary stays rejected by the allow-listed command surface
        (:meth:`_run`); this is the third bounded, fixed-shape
        exception to it, alongside ``deliver_intake_envelope`` and
        ``confirm_channel_dialog``. The target surface is never focused
        and no screen content is read here.
        """

        await self._spawn(
            (
                *self._argv_base,
                "send",
                "--workspace",
                ref.workspace_uuid,
                "--surface",
                ref.surface_uuid,
                adoption_probe_text(nonce),
            )
        )

    async def send_adoption_probe_if_empty(
        self,
        ref: CmuxSurfaceRef,
        nonce: str,
        *,
        ownership: PaneInputToken | None,
        lines: int = 40,
    ) -> ProbeSendResult:
        """Re-read the composer, then send the probe only when that read
        showed it empty -- TWO sequential cmux round trips, only ever
        run while the caller holds a :class:`PaneInputToken` for
        exactly this pane.

        HONEST STATEMENT OF WHAT THIS IS (Sol correction f53b8ff7
        packet 2, superseding the 2026-09-17 wording): this is
        :meth:`read_screen` followed by :meth:`send_adoption_probe` --
        one ``read-screen`` subprocess, then one ``send`` subprocess.
        It is NOT atomic. The cmux CLI has no compare-and-send verb and
        no pane-input lock (verified against ``cmux --help`` and
        ``cmux capabilities``; see the module docstring), so between
        the read subprocess returning and the send subprocess starting
        an operator keystroke or paste CAN land in the composer and
        would be corrupted or submitted by the probe's trailing Return.
        Wrapping the two calls in one Python method removes none of
        that terminal-side TOCTOU.

        The ONLY thing that closes the window is exclusive pane-input
        ownership for the whole check-and-send interval, which is what
        ``ownership`` attests: a :class:`PaneInputToken` granted by a
        :class:`PaneInputOwnership` port for exactly ``ref``. Without
        one (``ownership is None``) this method FAILS CLOSED: it spawns
        NO subprocess at all -- not the read, not the send -- and
        answers ``"probe_unavailable"``. A token for a different pane
        is refused with ``ValueError`` before any subprocess exists.
        The production adapter implements no ownership port, so in
        production composition this method never sends.

        With a token: ``"draft_present"`` when its own read (taken as
        late as possible before the send) shows a staged draft --
        nothing is sent -- else ``"sent"`` once the probe and its
        Return were handed to cmux.
        """

        if lines <= 0 or lines > 2000:
            raise ValueError(
                "cmux read-screen line count must be a positive int no "
                "greater than 2000"
            )
        adoption_probe_text(nonce)  # validate the nonce before anything
        if ownership is None:
            # Fail closed: no exclusive pane-input ownership, no send --
            # and no read either, since a read whose result cannot be
            # acted on safely would only invite a caller to act on it.
            return "probe_unavailable"
        if ownership.ref != ref:
            raise ValueError(
                "the pane-input ownership token does not cover the target pane"
            )
        screen = await self.read_screen(ref, lines=lines)
        if staged_draft_line(screen) is not None:
            return "draft_present"
        await self.send_adoption_probe(ref, nonce)
        return "sent"

    async def _execute(self, command: str, *arguments: str) -> str:
        return await self._spawn(
            (
                *self._argv_base,
                "--id-format",
                "uuids",
                command,
                *arguments,
            )
        )

    async def _spawn(self, argv: tuple[str, ...]) -> str:
        environment = {
            key: value
            for key, value in self._base_env.items()
            if key != CMUX_SOCKET_PASSWORD_ENV
        }
        environment["CMUX_QUIET"] = "1"
        if self._password_source is not None:
            password = self._password_source()
            if password:
                environment[CMUX_SOCKET_PASSWORD_ENV] = password
        try:
            process = await self._process_factory(
                *argv,
                env=environment,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except CmuxError:
            raise
        except Exception as error:
            # The launch failure is reported by type only so no path,
            # argv, or environment fragment can leak through it.
            raise CmuxUnavailable(
                f"cmux CLI could not start: {type(error).__name__}"
            ) from None
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=self._timeout_seconds
            )
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise CmuxUnavailable("cmux command timed out") from None
        except asyncio.CancelledError:
            # INFRA-300 (Sol correction 01676fe1, packet 2): a caller
            # cancelled mid-command -- the restore's trust watcher settled
            # at its shared deadline or by early registration -- owns
            # this child until it is dead and reaped. Kill and wait
            # BEFORE the cancellation propagates so no cmux process
            # outlives the operation that reported itself settled.
            with suppress(ProcessLookupError):
                process.kill()
            with suppress(Exception):
                await asyncio.shield(process.wait())
            raise
        if process.returncode != 0:
            if _ACCESS_DENIED_MARKER in (stderr or b""):
                raise CmuxAccessDenied("cmux socket denied this process")
            raise CmuxUnavailable(
                f"cmux command failed with exit {process.returncode}"
            )
        return (stdout or b"").decode("utf-8", errors="replace")


def _first_uuid(output: str) -> str | None:
    found = _UUID_PATTERN.search(output)
    return None if found is None else found.group(0)


def _process_entries(
    processes: object,
) -> tuple[tuple[str, ...], tuple[int, ...]]:
    """Flatten a cmux process tree to parallel names and PIDs.

    Tree order is preserved. A node without a name is skipped; a node
    whose pid is missing or malformed keeps its name with pid ``0`` so
    the parallel arrays never drift.
    """

    names: list[str] = []
    pids: list[int] = []
    stack: list[object] = (
        list(reversed(processes)) if isinstance(processes, list) else []
    )
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        name = node.get("name")
        if name:
            names.append(str(name))
            raw_pid = node.get("pid")
            pids.append(raw_pid if isinstance(raw_pid, int) else 0)
        children = node.get("children")
        if isinstance(children, list):
            stack.extend(reversed(children))
    return tuple(names), tuple(pids)
