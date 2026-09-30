"""Code-owned ingestion of a classic seat's own provider-capacity
terminal outcome, from managed runtime state and the seat's own
surface only -- never from caller-supplied text.

Structural rule (INFRA-382 correction 423324f1 packet 1 follow-up),
``_classify_pre_footer_lines``: a sticky composer/assistant block
(the live composer glyph with text, or an open assistant-marker reply)
that opens as the very FIRST candidate line of the pre-footer scan --
before any native outcome, chrome, or completed turn has been seen at
all -- TOP-LOCKS the remainder of that scan: every following line is
disqualified as evidence, and the scan is reported as still-open no
matter what internal shape appears afterward. This is narrower than a
general nesting-depth stack, and is justified by the real TUI's own
fixed layout rather than an arbitrary special case: the live composer
is always rendered directly above the footer, and an open assistant
reply is always preceded by its own prompt or by prior native chrome
-- neither can be the genuine, currently-open thing AND have the
render's own independent resolution appear below it within the same
bounded read. A read that starts ON one of those markers therefore has
nothing but that marker's own content between it and the footer, so
nothing below it -- not a blank paragraph followed by a native status
marker, not a further composer/assistant line "closing" it -- can be
trusted as a real, separate render event; a paste reproducing this
native shape would look identical. This is what makes prefixing the
COMPLETE, byte-identical committed fixture (its own footer, internal
turns, and native markers included) with an open draft/explanation
refuse, while the genuine, unprefixed fixture -- whose first line is
ordinary chrome, never a sticky opener -- is completely unaffected:
the rule fires only when the wrapper marker is the absolute first
thing in the read.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import psutil

from hermes_orchestrator.channel_reconnect import durable_lead_cwds
from hermes_orchestrator.claude import (
    LIMIT_APOSTROPHE_CLASS,
    MONTHLY_SPEND_LIMIT_KIND,
    classify_limit_text,
)
from hermes_orchestrator.cmux import CmuxControlPort, CmuxError
from hermes_orchestrator.cmux_surfaces import CmuxBinding, CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.managed_launches import ManagedLaunchRecord, newest_launch
from hermes_orchestrator.process_identity import (
    ClaudeRootAmbiguous,
    ProcessCandidate,
    WhichResolver,
    claude_tokens_same_executable,
    live_claude_root,
)
from hermes_orchestrator.process_identity import (
    default_claude_which as _default_which,
)
from hermes_orchestrator.provider_routes import (
    FIRST_PARTY_MAX,
    MAX_ROUTE_SCRUBBED_KEYS,
    parse_limit_reset,
)
from hermes_orchestrator.seat_evidence import (
    SeatAuthority,
    SeatCapacityObservation,
    evidence_key_for,
)

__all__ = [
    "SEAT_CAPACITY_LIMIT_KINDS",
    "SEAT_CAPACITY_LINE_LIMIT",
    "SEAT_CAPACITY_SCREEN_LINES",
    "SEAT_CAPACITY_TAIL_LINES",
    "WATCHDOG_LIMIT_KINDS",
    "CmuxSeatCapacitySweep",
    "ProvenSeatRoot",
    "SeatAuthority",
    "SeatCapacityEvidence",
    "SeatCapacityObservation",
    "freeze_seat_authority",
    "parse_seat_capacity_screen",
    "prove_seat_root",
]

#: The cap families a classic seat's terminal line is durable evidence
#: for. A session cap is deliberately absent: it names no weekly Fable
#: horizon and must never make an unrelated profile ineligible.
SEAT_CAPACITY_LIMIT_KINDS: frozenset[str] = frozenset(
    {"fable", MONTHLY_SPEND_LIMIT_KIND}
)
#: How many trailing content lines are inspected for a CONTRADICTING
#: family once the current outcome is identified. The outcome itself is
#: always the last content line.
SEAT_CAPACITY_TAIL_LINES = 12
#: How many screen lines are requested from cmux per seat per tick.
SEAT_CAPACITY_SCREEN_LINES = 40
#: The bound on the one line that travels past this boundary.
SEAT_CAPACITY_LINE_LIMIT = 200

# Lines that are terminal chrome rather than content: empty, box/rule
# drawing, a bare prompt, the shortcut hint and the mode hint. They may
# follow the current outcome without making it history.
_CHROME_LINE = re.compile(
    r"^(?:[\s─━═╭╮╰╯│┃┌┐└┘├┤┬┴┼·…\-_=]*|[>❯$%]\s*|\?.*|⏵.*|esc .*|ctrl\+.*)$"  # noqa: RUF001
)
# Lines that OPEN a user or assistant transcript block: a user prompt
# echo (a prompt glyph followed by text), a Claude Code transcript
# bullet, a box-drawn quote glyph, or quoted text. Every such line
# disqualifies itself as evidence, and closes any block already open
# (a new turn started). Whether it keeps the block open afterward,
# across the blank/chrome lines that follow, splits on the glyph:
# see ``_OPEN_BLOCK_MARKER_LINE`` below.
_BLOCK_START_LINE = re.compile(
    r"^(?:[❯>]\s*\S|[⏺●✻⎿│┃\"'`])"  # noqa: RUF001
)
# The subset of ``_BLOCK_START_LINE`` markers whose block is "sticky":
# it stays open until the NEXT block-start marker line, never closed
# by a blank line, a bare chrome/rule (``_CHROME_LINE``), or any
# number of ordinary unmarked content lines in between (INFRA-302
# packet 2 correction). This is the live composer glyph, whose
# still-open, unbounded paste or draft has no per-line marker of its
# own, and every assistant-transcript marker, whose tool output or
# quoted content is equally not bounded by a single paragraph or a
# single unmarked continuation line. A further block-start line closes
# a sticky block by opening its own block in its place (that line
# itself is still evaluated as inside the block it is closing).
# Consequently a cap line that directly follows an open sticky block
# -- including one that follows an assistant ``⏺`` reply with no
# marker of its own -- is AMBIGUOUS and refuses: this parser cannot
# tell an unmarked native outcome line from a still-open quotation, so
# it never trusts one on the strength of an unmarked line alone.
#
# A plain ``>``-prefixed line is different: it is Claude Code's own
# render of an already-submitted, complete prior turn, so it is
# non-sticky -- once its paragraph ends at the next blank or chrome
# line, the submission is known-complete and that closes the block
# immediately (its own ordinary unmarked continuation lines stay
# disqualified until then, exactly like quoted content would) -- the
# classic seat's real shape (capped immediately after its dispatch
# prompt, with no assistant reply at all) depends on this: a session
# that never got to reply is still positively identified, not read as
# an unresolved quotation.
_OPEN_BLOCK_MARKER_LINE = re.compile(
    r"^(?:❯\s*\S|[⏺●✻⎿│┃\"'`])"  # noqa: RUF001
)
_FENCE_LINE = re.compile(r"^\s*(?:```|~~~)")

# -- INFRA-382 packet 1: native session-footer recognition, integrated
# with a bespoke structural currentness proof for this exact TUI shape
# rather than an independent raw-screen regex ---------------------------
#
# The fixed five-line native auto-continue footer Claude Code renders
# below its composer once a session cap is hit: two rules bracketing an
# EMPTY live composer (proof this is the CURRENT, unsubmitted prompt --
# never a historical rendering, since only the live composer is ever
# genuinely empty) followed by the two ``⚠`` status lines the TUI shows
# nowhere else. The clock is captured so it can be cross-checked
# against the newest applicable native outcome line found before it.
_SESSION_FOOTER_RULE = re.compile(r"^─{10,}$")
_SESSION_FOOTER_WARNING_1 = re.compile(
    r"^⚠ Usage limit reached · continuing automatically at "
    r"(?P<clock>\d{1,2}:\d{2}[ap]m) · esc to cancel$"
)
_SESSION_FOOTER_WARNING_2 = re.compile(r"^⚠ /usage-credits to continue now$")
# The live composer row inside that box. INFRA-382 (critique F5):
# recognized by its glyph, NOT by being empty. Requiring exact
# emptiness meant a single typed-but-unsubmitted character -- an
# operator keystroke, a partially delivered nudge -- produced no
# footer index at all and the whole detector fell through to
# ``uncertain``. The two ``⚠`` rows below the box carry the proof
# that this is the TUI's own current auto-continue footer; the
# composer's CONTENTS carry none.
_COMPOSER_LINE = re.compile(r"^❯")  # noqa: RUF001

# The native session-outcome row the auto-continue mechanism prints
# above its own footer (and, restated, through the assistant glyph
# whenever the wait re-triggers mid-turn, see
# ``_NATIVE_ANNOUNCEMENT_MARKER`` below): always exactly this shape,
# always indented under whatever preceded it.
# The apostrophe class is ``claude.LIMIT_APOSTROPHE_CLASS`` itself
# (INFRA-382 critique F2): spelling it again here as a raw-string
# ``['\\u2019]`` matched the literal characters of the escape
# and MISSED the typographic apostrophe, so this classifier and
# ``claude.classify_limit_text`` disagreed on the same provider copy.
_SESSION_NATIVE_OUTCOME_LINE = re.compile(
    r"^⎿\s+(You" + LIMIT_APOSTROPHE_CLASS + r"ve hit your session limit · resets "
    r"\d{1,2}:\d{2}[ap]m \([^)]+\))\s*$"
)

# Trailing status chrome the TUI renders directly below its OWN footer
# -- the permission/shell-count line, the current-branch indicator, and
# one row per running subagent -- never a newer turn's content (P1
# correction): each is recognized ONLY in its fixed positional slot
# (see ``_footer_superseded`` below), never by glyph-plus-token-count
# alone -- an arbitrary single-token assistant reply such as
# ``"⏺ Done"`` shares the branch indicator's own glyph and shape, so
# the shape alone can never distinguish them.
_FOOTER_BYPASS_LINE = re.compile(r"^⏵⏵\s")
_FOOTER_BRANCH_LINE = re.compile(r"^⏺\s+[\w./-]+$")
_FOOTER_AGENT_STATUS_LINE = re.compile(r"^◯\s")

# Recognized native/status markers: a bounded, self-terminating
# annotation on whatever preceded it (P1 correction). Whether one
# closes a currently open STICKY composer/assistant block follows the
# SAME structural rule as the established nested-``>``-inside-sticky
# exception below: never unconditionally (a block opened by a live
# composer/assistant marker closes only by that parser's own
# structural rule) -- see ``_classify_pre_footer_lines``.
_NATIVE_STATUS_MARKER = re.compile(r"^[✻⎿]")
_NATIVE_ANNOUNCEMENT_MARKER = re.compile(r"^[⏺●]\s*Usage limit reached\b")


def _footer_indices(lines: Sequence[str]) -> list[int]:
    """Every line index in ``lines`` where the fixed five-line native
    session footer begins."""

    found: list[int] = []
    limit = len(lines) - 4
    for index in range(max(limit, 0)):
        if (
            _SESSION_FOOTER_RULE.match(lines[index].strip())
            and _COMPOSER_LINE.match(lines[index + 1].strip())
            and _SESSION_FOOTER_RULE.match(lines[index + 2].strip())
            and _SESSION_FOOTER_WARNING_1.match(lines[index + 3].strip())
            and _SESSION_FOOTER_WARNING_2.match(lines[index + 4].strip())
        ):
            found.append(index)
    return found


@dataclass(frozen=True, slots=True)
class _PreFooterCandidate:
    """One non-blank, non-chrome, non-fence-delimiter line found while
    scanning the screen strictly before a candidate footer, carrying
    whether it is disqualified as applicable evidence under the ONE
    shared quote/fence/currentness proof below."""

    raw: str
    line: str
    disqualified: bool


def _classify_pre_footer_lines(
    lines: Sequence[str],
) -> tuple[bool, list[_PreFooterCandidate]]:
    """The ONE quote/fence/current-tail state proof (P1 correction),
    shared by the footer's OWN currentness check and by every
    candidate native/family outcome line found before it -- never two
    independent mechanisms. Built directly on the established parser's
    own composer/assistant block and fence tracking
    (``_BLOCK_START_LINE``/``_OPEN_BLOCK_MARKER_LINE``/``_CHROME_LINE``/
    ``_FENCE_LINE``, including the nested-``>``-inside-sticky
    exception, Sol correction 3d730c76), extended with exactly the ONE
    additional rule this native TUI shape needs: a native status/
    announcement marker (``_NATIVE_STATUS_MARKER``/
    ``_NATIVE_ANNOUNCEMENT_MARKER``) is a bounded, self-terminating
    annotation that CAN close a currently open sticky composer/
    assistant block -- but, exactly like a nested ``>`` prompt, only
    once a genuine paragraph boundary (a blank, a chrome/rule line, or
    a fence) has been seen since that block opened. A native marker
    found as the very next content line after a block's own opening
    line, with nothing separating them, is indistinguishable from a
    paste of it and stays nested: it is NEVER an unconditional closer,
    regardless of position -- a block opened by a live composer glyph
    or an assistant marker closes only by this same structural rule.
    This is exactly what lets the real TUI's routine alternating
    status chatter (a genuinely completed prompt or reply, a blank,
    then the next native status line) resolve cleanly turn over turn,
    while a draft or explanation that pastes this exact shape with no
    separating paragraph stays genuinely open.

    ONE further structural rule, narrower than a general nesting-depth
    stack (INFRA-382 correction 423324f1 packet 1 follow-up): a sticky
    composer/assistant block that opens as the very FIRST candidate
    line of this scan -- with no native outcome, completed turn, or any
    other content preceding it at all -- is TOP-LOCKED for the rest of
    the scan. In the real TUI, the live composer glyph (with text) and
    an open assistant reply are rendered at a FIXED position (the
    composer sits directly above the footer; an assistant reply is
    always preceded by its own prompt or by prior native chrome), so a
    bounded read can genuinely start ON one of those markers only when
    everything below it, up to the footer, is that same block's own
    content -- there is no position left in the render for a real,
    independent resolution to occur in between. Once top-locked, no
    interior line can close it: not a blank-then-native-marker (the
    established nested-native-marker exception below), and not a
    further composer/assistant block-start line replacing it (the
    established "a further block-start closes a sticky block" rule
    above) -- both of those closes are exactly what a paste of this native TUI's own
    shape would reproduce, with no separating render event the parser
    can trust. This is what makes the COMPLETE, byte-identical fixture
    -- footer, internal turns, and all -- refuse when prefixed with an
    open draft/explanation, while the genuine, unprefixed fixture (whose
    first line is never a sticky block-start) is completely unaffected.

    Returns ``(still_open, candidates)``: ``still_open`` is whether a
    fence, a still-sticky block, or a top-locked scan is open at the
    very end of ``lines`` (the footer's OWN structural currentness
    proof); ``candidates`` is one entry per non-blank, non-chrome,
    non-fence-delimiter line, each carrying whether IT is disqualified
    -- quoted or fenced for ordinary content, genuinely nested (rather
    than a resolved, self-authoritative annotation) for a native
    marker, or top-locked for anything at all once a top-of-scan draft
    has opened.
    """

    in_fence = in_block = sticky = since_break = top_locked = False
    candidates: list[_PreFooterCandidate] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            if in_block:
                since_break = True
                if not sticky:
                    in_block = False
            continue
        if _FENCE_LINE.match(line):
            in_fence = not in_fence
            if in_block:
                since_break = True
                if not sticky:
                    in_block = False
            continue
        if _CHROME_LINE.match(line):
            if in_block:
                since_break = True
                if not sticky:
                    in_block = False
            continue
        if _NATIVE_STATUS_MARKER.match(line) or _NATIVE_ANNOUNCEMENT_MARKER.match(
            line
        ):
            # Nested: a sticky block is open, directly (no paragraph
            # boundary observed yet since it opened) -- indistinguishable
            # from a paste of this exact native shape, so it neither
            # counts as evidence nor closes the enclosing block.
            nested = in_block and sticky and not since_break
            candidates.append(
                _PreFooterCandidate(
                    raw, line, disqualified=top_locked or in_fence or nested
                )
            )
            if not nested:
                in_block, sticky, since_break = True, False, False
            continue
        starts_block = bool(_BLOCK_START_LINE.match(line))
        # A sticky opener with nothing at all before it top-locks the
        # scan (see the docstring rule above) -- computed from whether
        # any candidate has been recorded yet, i.e. strictly before this
        # line's own (always-disqualified) entry is appended below.
        opens_top_lock = (
            not candidates
            and starts_block
            and bool(_OPEN_BLOCK_MARKER_LINE.match(line))
        )
        candidates.append(
            _PreFooterCandidate(
                raw,
                line,
                disqualified=top_locked or in_fence or in_block or starts_block,
            )
        )
        if opens_top_lock:
            top_locked = True
        if starts_block:
            opens_sticky = bool(_OPEN_BLOCK_MARKER_LINE.match(line))
            if in_block and sticky and not opens_sticky:
                # Sol correction 3d730c76: a plain ``>`` line nested
                # inside an open sticky block never replaces it.
                continue
            in_block, sticky, since_break = True, opens_sticky, False
    return top_locked or in_fence or (in_block and sticky), candidates


def _complete_input_box_at(lines: Sequence[str], index: int) -> bool:
    """Whether a COMPLETE live input box -- rule, composer row, rule
    -- begins at ``lines[index]``.

    INFRA-382 (critique F1): this is the pane's own current,
    interactive prompt. Rendered BELOW a session footer it is the
    decisive proof that the footer above it is not the pane's own
    current outcome -- the seat is sitting at a healthy prompt, and
    what is above is a transcript it was shown (a control message
    quoting a capped pane, an operator paste), not a cap it is
    itself waiting out. A real footer's OWN box is lines +0..+2 of
    the footer and therefore never appears in its ``trailing``.
    """

    if index + 2 >= len(lines):
        return False
    return bool(
        _SESSION_FOOTER_RULE.match(lines[index].strip())
        and _COMPOSER_LINE.match(lines[index + 1].strip())
        and _SESSION_FOOTER_RULE.match(lines[index + 2].strip())
    )


def _footer_superseded(trailing: Sequence[str]) -> bool:
    """Whether anything in ``trailing`` (the screen strictly after a
    candidate footer's own fixed five lines) is genuinely newer work
    rather than the TUI's own permitted footer chrome/agent-status area
    (P1 correction): a strict, POSITIONALLY FIXED grammar rather than
    "assistant glyph plus token count" -- the bypass-permission/shell-
    count line, then (ONLY directly in that slot) the single current-
    branch indicator, then any number of subagent status rows. Each
    shape is recognized only in its fixed slot, so an arbitrary single-
    token assistant reply such as ``"⏺ Done"`` -- which shares the
    branch indicator's own glyph and shape, and is not preceded by the
    bypass line -- is never mistaken for permitted chrome. Anything
    else -- a new composer submission, a new assistant reply, or
    ordinary text such as "Build completed successfully." -- makes the
    footer historical."""

    # 0: nothing recognized yet; 1: the bypass line has been seen (the
    # ONLY position the branch indicator is ever trusted from); 2: the
    # branch indicator has also been seen. Only blanks, chrome, and
    # subagent status rows may still follow from either 1 or 2.
    stage = 0
    for position, raw in enumerate(trailing):
        line = raw.strip()
        if not line:
            continue
        # Checked before the generic chrome rule: the bypass line's own
        # ``⏵`` glyph would otherwise also match ``_CHROME_LINE``'s
        # generic hint-line alternative, silently skipping the stage
        # transition that makes the branch slot meaningful.
        if stage == 0 and _FOOTER_BYPASS_LINE.match(line):
            stage = 1
            continue
        # Checked before the generic chrome rule for the same reason
        # (INFRA-382 critique F1): every row of a live input box --
        # both rules and the composer glyph -- matches ``_CHROME_LINE``
        # individually, so the generic rule silently skipped the one
        # shape that proves the footer above is not this pane's own
        # outcome. The whole three-row shape, not a single rule, is
        # what counts: a footer's own trailing chrome contains no
        # composer row.
        if _complete_input_box_at(trailing, position):
            return True
        if _CHROME_LINE.match(line):
            continue
        if stage == 1 and _FOOTER_BRANCH_LINE.match(line):
            stage = 2
            continue
        if stage >= 1 and _FOOTER_AGENT_STATUS_LINE.match(line):
            stage = 2
            continue
        return True
    return False


def _newest_applicable_outcome(
    candidates: Sequence[_PreFooterCandidate], *, footer_clock: str
) -> SeatCapacityEvidence | None:
    """The newest (last, in document order) native session outcome or
    general fable/monthly-spend cap line among ``candidates`` (the
    screen strictly before a validated-current footer, already
    classified by the ONE shared proof above) that is NOT disqualified:
    family precedence is simply "the newest wins" (P1) -- a newer
    monthly-spend or Fable outcome, found after the last matching
    session line, is returned in its own family instead of ``"session"``
    (monthly-spend stays horizonless downstream: its ``limit_kind`` is
    never ``"fable"``/``"session"``, so no reset is ever attached to
    it). A winning ``"session"`` outcome must still name the SAME reset
    clock the footer itself displayed -- a mismatch (a stale or
    conflicting session line) refuses outright rather than trusting
    either one."""

    newest: tuple[str, str] | None = None
    for candidate in candidates:
        if candidate.disqualified:
            continue
        native = _SESSION_NATIVE_OUTCOME_LINE.match(candidate.line)
        if native is not None:
            newest = ("session", native.group(1))
            continue
        at_column_zero = candidate.raw[:1] not in (" ", "\t")
        if not at_column_zero:
            continue
        kind = classify_limit_text(candidate.line)
        if kind is not None and kind in SEAT_CAPACITY_LIMIT_KINDS:
            newest = (kind, candidate.line)
    if newest is None:
        return None
    kind, line = newest
    if kind == "session" and f"resets {footer_clock} (" not in line:
        # A newest session line that names a DIFFERENT reset than the
        # footer itself is conflicting evidence, never a fallback to
        # whichever one "looks newer" -- refuse outright (P1).
        return None
    return SeatCapacityEvidence(limit_kind=kind, line=line[:SEAT_CAPACITY_LINE_LIMIT])


def _current_session_footer_evidence(screen: str) -> SeatCapacityEvidence | None:
    """The ONE bounded native-session-footer proof (P1): select the
    current footer (the last one, in the live pane, outside every open
    composer/assistant quotation and fence, not superseded by newer
    ordinary or assistant work) and the newest applicable native
    provider outcome before it, together, from ONE shared classification
    of the lines before it (``_classify_pre_footer_lines``). Returns
    ``None`` both when no footer shape is present at all (the caller
    falls through to the general per-line classifier, which still
    separately recognizes plain, footer-less session-family text once
    opted in) and when a footer IS present but fails any part of this
    proof (quoted, superseded, or no matching/conflicting outcome
    before it) -- the latter case is a hard refusal: the caller must
    NOT fall through to the general classifier and risk picking up
    unrelated trailing text.
    """

    lines = screen.splitlines()
    footers = _footer_indices(lines)
    if not footers:
        return None
    footer_index = footers[-1]
    quoted, candidates = _classify_pre_footer_lines(lines[:footer_index])
    if quoted:
        return None
    if _footer_superseded(lines[footer_index + 5 :]):
        return None
    # ``_footer_indices`` matched ``_SESSION_FOOTER_WARNING_1`` on this
    # exact line to yield ``footer_index`` at all, so this re-match
    # cannot be ``None``.
    warning_match = _SESSION_FOOTER_WARNING_1.match(lines[footer_index + 3].strip())
    return _newest_applicable_outcome(candidates, footer_clock=warning_match["clock"])


#: INFRA-402: the families the response watchdog accepts as the pane's
#: own usage-limit outcome. Wider than :data:`SEAT_CAPACITY_LIMIT_KINDS`
#: by the session cap ("You've hit your session limit · resets 6:20pm
#: (America/Chicago)"): a session-capped lead is exactly as unable to
#: read its wake as a Fable-capped one, and the watchdog's remedy is an
#: in-place account switch for THIS seat's own profile -- it never
#: marks an unrelated profile, which is why the rotation sweep's set
#: above still leaves the session family out.
WATCHDOG_LIMIT_KINDS: frozenset[str] = SEAT_CAPACITY_LIMIT_KINDS | {"session"}
#: How many pane rows one wrapped banner may span.
_WRAPPED_BANNER_MAX_ROWS = 4


@dataclass(frozen=True, slots=True)
class SeatCapacityEvidence:
    """One classified terminal outcome read from a seat's own surface."""

    limit_kind: str
    line: str


def parse_seat_capacity_screen(
    screen: str,
    *,
    tail_lines: int = SEAT_CAPACITY_TAIL_LINES,
    limit_kinds: frozenset[str] = SEAT_CAPACITY_LIMIT_KINDS,
) -> SeatCapacityEvidence | None:
    """Positively identify the seat's CURRENT native outcome, or ``None``.

    A cap line is evidence only when it is the last content line
    (chrome ignored) AND: it sits at column 0 (never an indented
    continuation), it is outside any fenced block, and no user or
    assistant transcript block is open over it. A block opened by the
    live composer glyph or an assistant marker is "sticky": it stays
    open across any blank lines, chrome/rule lines, AND any number of
    ordinary unmarked content lines that follow -- none of those is
    proof the quoted block ended (INFRA-302 packet 2 correction) -- and
    it closes only at the NEXT block-start marker line (another live
    composer glyph, a completed ``>`` prompt, or another assistant
    marker), which closes it by opening its own block in its place. A
    wrapped, multiline quotation is therefore refused in full, no
    matter how many unmarked continuation lines, blank paragraphs or
    rendered rules it contains before the quoted cap literal. A cap
    line that directly follows an open sticky block is AMBIGUOUS and
    refuses -- this includes a cap that directly follows an assistant
    marker (``⏺``) reply with no marker of its own: if the real TUI
    ever renders the native outcome that way, this parser cannot
    distinguish it from a still-open quotation of one, and correctly
    never trusts it.

    A plain ``>``-prefixed prompt is different: it is Claude Code's own
    render of an already-submitted, complete turn, so it is
    non-sticky and closes at the very next blank or chrome line (its
    own unmarked continuation lines stay disqualified until then,
    exactly like quoted content would) -- a classic seat capped
    immediately after its dispatch prompt, with no assistant reply at
    all, is still positively identified this way, not read as an
    unresolved quotation. Put together, a cap line is native only when
    no block is open at that point in the bounded read: it follows a
    completed ``>`` prompt closed at its blank, it follows the top of
    the read with no block ever having opened, or it directly follows
    such a close boundary that is not itself a quoting context.

    A bounded read with an odd number of fence markers may have begun
    inside a fence opened above the visible window (or opened one here
    that never closed): its fence state cannot be trusted at all, so
    the whole read refuses as ambiguous. A different family among the
    trailing ``tail_lines`` is likewise ambiguous and refuses.

    INFRA-402: ``limit_kinds`` names the families the caller accepts
    (the rotation sweep's :data:`SEAT_CAPACITY_LIMIT_KINDS` by default;
    the response watchdog passes :data:`WATCHDOG_LIMIT_KINDS`). A
    banner the pane WRAPPED over several rows is also positively
    identified: its rows are the pane's trailing run of directly
    adjacent content rows (no blank, chrome or fence between them),
    two to ``_WRAPPED_BANNER_MAX_ROWS`` of them; every row passes every
    rule above (column 0, no fence, no open block); the run starts its
    paragraph by construction; its FIRST row classifies; and no row but
    the last ends in a full stop (a complete line followed by more
    output is a stale cap, refused as it always was). The tail
    rows are deliberately not parsed -- provider copy changes must not
    turn a wrapped banner into a silent false negative -- and prose
    cannot reach this path, because assistant prose sits under a
    sticky marker block. The evidence line is the rows joined with a
    space.
    """

    # The current TUI puts native capacity status BELOW its composer.
    # Integrated with the parser's own structural currentness proof (P1
    # correction): select the CURRENT footer (the last one, outside
    # every open quotation/fence, not superseded by newer work)
    # together with the newest applicable native outcome before it, as
    # ONE bounded proof -- never an independent raw-screen regex blind
    # to quotation or supersession. A footer shape that IS present but
    # fails any part of this proof is a hard refusal (fails closed): it
    # never falls through to the general classifier below, which could
    # otherwise pick up unrelated trailing text as if it were the
    # seat's own outcome.
    # The footer proof is only ever consulted by a caller that accepts
    # the session family at all (the response watchdog's
    # :data:`WATCHDOG_LIMIT_KINDS`); the rotation sweep's default set
    # never takes this path.
    if "session" in limit_kinds and _footer_indices(screen.splitlines()):
        return _current_session_footer_evidence(screen)

    # An odd total means this read cannot tell an opening fence from a
    # closing one -- refuse before trusting any per-line fence state.
    fence_markers = sum(
        1 for raw in screen.splitlines() if _FENCE_LINE.match(raw.strip())
    )
    if fence_markers % 2 != 0:
        return None

    content: list[tuple[str, bool]] = []
    # INFRA-402: the screen row each content entry came from, so a
    # wrapped banner's rows can be proven directly adjacent.
    rows: list[int] = []
    in_fence = False
    in_block = False
    # Whether the currently open block (if any) is "sticky": persists
    # across blank/chrome lines and ordinary unmarked content, closing
    # only at the next block-start marker line. ``False`` for a
    # non-sticky (completed ``>`` prompt) block, which closes at the
    # very next blank/chrome line instead; meaningless while
    # ``in_block`` is ``False``.
    sticky = False
    for row_index, raw in enumerate(screen.splitlines()):
        line = raw.strip()
        if not line:
            # A blank paragraph break never closes a sticky block; it
            # does close a non-sticky (completed ``>`` prompt) one.
            if in_block and not sticky:
                in_block = False
            continue
        if _FENCE_LINE.match(line):
            in_fence = not in_fence
            # A fence delimiter is a concrete rendered boundary for a
            # completed ``>`` prompt (non-sticky), exactly like a blank
            # line is -- but NEVER proof that a sticky composer/assistant
            # quotation ended (Sol correction 3d730c76, fd958696 packet
            # 2): a balanced fence interlude quoted INSIDE such a block is
            # still that block's content, and the line after its closing
            # fence is still quoted. Only a positively established
            # block-start marker closes a sticky block.
            if in_block and not sticky:
                in_block = False
            continue
        if _CHROME_LINE.match(line):
            # A rendered rule or other chrome likewise never closes a
            # sticky block; it does close a non-sticky one.
            if in_block and not sticky:
                in_block = False
            continue
        at_column_zero = raw[:1] not in (" ", "\t")
        starts_block = bool(_BLOCK_START_LINE.match(line))
        disqualified = in_fence or in_block or starts_block or not at_column_zero
        content.append((line, disqualified))
        rows.append(row_index)
        if starts_block:
            opens_sticky = bool(_OPEN_BLOCK_MARKER_LINE.match(line))
            if in_block and sticky and not opens_sticky:
                # Sol correction 3d730c76 (fd958696 packet 2): a plain
                # ``>`` line INSIDE an open sticky composer/assistant
                # block is a nested blockquote of that block's own
                # content, not a completed prior turn -- it never
                # replaces the enclosing sticky block with a non-sticky
                # one (whose next blank would have closed it and let a
                # later quoted line pass as native). The enclosing
                # quotation context survives, exactly as it was.
                continue
            # A new block-start line closes whatever was open before
            # (a new turn started) by opening its own block in its
            # place: sticky for the live composer glyph or an
            # assistant marker, non-sticky for a plain ``>`` prompt.
            in_block = True
            sticky = opens_sticky
        # An ordinary, unmarked content line is never itself a
        # positive boundary (INFRA-302 packet 2 correction): it
        # neither opens nor closes a block, so a sticky block -- or a
        # non-sticky one still inside its own paragraph -- stays
        # exactly as it was.
    if not content:
        return None
    last, disqualified = content[-1]
    if disqualified:
        return None
    kind = classify_limit_text(last)
    banner_rows = 1
    if kind is None:
        wrapped = _wrapped_banner(content, rows)
        if wrapped is None:
            return None
        kind, last, banner_rows = wrapped
    if kind not in limit_kinds:
        return None
    tail = content[-tail_lines:] if tail_lines > 0 else content[-banner_rows:]
    for line, _disqualified in tail[:-banner_rows]:
        other = classify_limit_text(line)
        if other is not None and other != kind and other in limit_kinds:
            return None
    return SeatCapacityEvidence(limit_kind=kind, line=last[:SEAT_CAPACITY_LINE_LIMIT])


def _wrapped_banner(
    content: Sequence[tuple[str, bool]], rows: Sequence[int]
) -> tuple[str, str, int] | None:
    """INFRA-402: ``(kind, joined line, row count)`` when the pane's
    trailing paragraph is one usage-limit banner wrapped over several
    rows, else ``None``. See :func:`parse_seat_capacity_screen`."""

    start = len(content) - 1
    while start > 0 and rows[start - 1] == rows[start] - 1:
        start -= 1
    paragraph = content[start:]
    # ``start`` is the first row of the trailing adjacent run, so the
    # run starts its paragraph by construction; a run longer than the
    # bound is ordinary output, not a banner.
    if not 2 <= len(paragraph) <= _WRAPPED_BANNER_MAX_ROWS:
        return None
    if any(disqualified for _line, disqualified in paragraph):
        return None
    kind = classify_limit_text(paragraph[0][0])
    if kind is None:
        return None
    # A row the pane wrapped stops mid-sentence. A non-final row ending
    # in a full stop is a complete line, so what follows it is later
    # output under a stale cap (refused since before INFRA-402), not
    # the banner's continuation.
    if any(line.endswith(".") for line, _d in paragraph[:-1]):
        return None
    return kind, " ".join(line for line, _d in paragraph), len(paragraph)


class SeatCapacityIngest(Protocol):
    """The cell service's identity-checked ingestion transition
    (``ProjectCellService.report_provider_limit``): refuses with
    ``ValueError`` and zero writes unless the observation's frozen
    authority is still exactly the live seat bound to its cell.
    ``reprove`` is the sweep's own re-freeze of that authority, run
    inside the mutation transaction; a ``False`` answer refuses."""

    def __call__(
        self,
        observation: SeatCapacityObservation,
        /,
        *,
        reprove: Callable[[], bool] | None = None,
    ) -> Mapping[str, Any]: ...


RootProbe = Callable[[str], ProcessCandidate | None]
EnvironReader = Callable[[int], Mapping[str, str] | None]
#: Resolves a profile alias to the directory a seat of that alias
#: launches from -- or, INFRA-406, to the SEVERAL directories it may
#: legitimately be running on: its seat-private directory and the
#: ``profiles.yaml`` directory it launched from before
#: ``config/seats.yaml`` moved it
#: (``cmux_surfaces.RegistryProfileDirectory.launch_dirs``). A seat
#: already running is never restarted to move it, so the proof accepts
#: either.
ProfileDirs = Callable[[str], Path | Sequence[Path] | None]


def _default_environ(pid: int) -> Mapping[str, str] | None:
    try:
        return dict(psutil.Process(pid).environ())
    except (psutil.Error, OSError):
        return None


def _profile_dirs(profile_dirs: ProfileDirs | None, alias: str) -> tuple[Path, ...]:
    """Every directory a seat of ``alias`` may legitimately be running
    on. Empty when the resolver is unwired, fails, or answers nothing --
    which refuses the proof, never skips it."""

    if profile_dirs is None:
        return ()
    try:
        found = profile_dirs(alias)
    except Exception:
        return ()
    if found is None:
        return ()
    if isinstance(found, str | Path):
        return (Path(found),)
    return tuple(Path(entry) for entry in found)


def _canonical_path(value: str) -> str:
    try:
        return os.path.realpath(value)
    except OSError:
        return value


def _root_runs_trusted_executable(
    argv: tuple[str, ...], *, which: WhichResolver
) -> bool:
    return bool(argv) and claude_tokens_same_executable(
        argv[0], "claude", which=which
    )


def _default_codex_executable() -> str | None:
    from hermes_orchestrator.codex_accounts import resolve_codex_executable

    return resolve_codex_executable()


def _root_runs_trusted_codex(
    argv: tuple[str, ...], *, codex_executable: Callable[[], str | None]
) -> bool:
    """Codex seats: ``argv[0]`` is an ABSOLUTE path resolving to the
    trusted native ``codex`` binary -- a managed Codex seat always
    launches through that absolute path (``codex_seat.seat_command``),
    so no bare-name search is ever needed or accepted."""

    if not argv or Path(argv[0]).name != "codex" or not Path(argv[0]).is_absolute():
        return False
    trusted = codex_executable()
    if trusted is None:
        return False
    return _canonical_path(argv[0]) == _canonical_path(trusted)


#: The environment variable naming the account directory a seat root of
#: each runtime must be running on.
_ACCOUNT_DIR_ENV = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}


def _model_from_argv(argv: Sequence[str]) -> str | None:
    for index in range(len(argv) - 1):
        if argv[index] == "--model":
            return argv[index + 1]
    return None


@dataclass(frozen=True, slots=True)
class ProvenSeatRoot:
    """One live ``claude`` root process, proven the exact managed seat
    for (cell_id, session_id, profile_alias, generation) by every
    per-process axis :func:`freeze_seat_authority` requires EXCEPT
    whether a durable launch's own ``seat_pid`` already, causally,
    names this root (INFRA-302 packets 1/2/3): a caller that is about
    to WRITE that causal pid for the first time, never merely observe
    an already-proven one, needs the axes below without that circular
    precondition.

    ``launch`` is the durable managed launch found for this exact
    (cell, session, generation) -- ``None`` when none exists. Its own
    ``seat_pid``, if already set, is never allowed to CONTRADICT
    ``root.pid`` (a launch already causally tied to a different live
    process refuses here); whether it must already be set at all, and
    to this exact pid, is each caller's own remaining precondition.
    """

    root: ProcessCandidate
    launch: ManagedLaunchRecord
    cwd: str


def prove_seat_root(
    database: Database,
    *,
    cell_id: str,
    session_id: str,
    profile_alias: str,
    generation: int,
    root: ProcessCandidate,
    profile_dirs: ProfileDirs | None = None,
    environ: EnvironReader = _default_environ,
    which: WhichResolver = _default_which,
    codex_executable: Callable[[], str | None] = _default_codex_executable,
) -> ProvenSeatRoot | None:
    """The per-process seat-root proof :func:`freeze_seat_authority`
    and an ordinary registration's launch-pid association
    (``ChannelHub._associate_seat_pid_for_registration``) both need,
    factored ONE way (INFRA-302 packets 1/2/3 correction): ``root``'s
    argv[0] resolves to the trusted Claude executable (never an
    interpreter running a same-named script in argv[1]); a durable
    managed launch exists for this exact cell/session/generation and,
    if it already names a seat pid, that pid is not a DIFFERENT
    process than ``root`` (never a foreign contradiction); ``root``'s
    own cwd equals one of the seat's durable worktree/lead cwds
    (``channel_reconnect.durable_lead_cwds``); the profile directory
    resolver must return at least one directory (an unwired resolver
    or a resolver failure refuses, never "skip") and ``root``'s own
    ``CLAUDE_CONFIG_DIR`` must equal ONE of them -- INFRA-406: a seat's
    seat-private directory and the ``profiles.yaml`` directory it
    launched from before ``config/seats.yaml`` moved it are both
    acceptable, because a running seat is never restarted to move it
    and every other axis still pins the process to this exact launch;
    ``root``'s environment must
    carry none of the route-changing keys a first-party Max launch
    always scrubs (``CLAUDE_CODE_USE_BEDROCK``/``AWS_PROFILE`` and
    siblings -- Bedrock is never a classic managed lead's intended
    route).

    INFRA-491: the launched ``--model`` is NOT an axis. The model is
    operator policy, changed per pane by ``/model`` or by relaunching
    the same session with a different ``--model``; the channel's seat
    proof (``channel_trust._argv_matches_template``) already treats the
    model value as a free slot, and this proof follows the same rule so
    a relaunched seat is never proven by one and silently refused by
    the other. The running model is still reported, as observed, on
    :attr:`SeatAuthority.model`.

    Every axis is mandatory (Merger correction 9c9f9386 packet 1):
    there is no weaker proof for a caller that left ``profile_dirs``
    unwired -- such a caller proves nothing.

    Codex seats: a root whose argv[0] is the trusted native ``codex``
    binary is proven by every same axis, with ``CODEX_HOME`` in place of
    ``CLAUDE_CONFIG_DIR`` (a Codex slot's ``config_dir`` is its
    ``CODEX_HOME``).

    Returns ``None`` on any failed axis, else the :class:`ProvenSeatRoot`
    -- ``root`` and the ``launch`` row this proof was checked against,
    unchanged, plus the canonical cwd actually matched.
    """

    if _root_runs_trusted_executable(root.argv, which=which):
        account_env = _ACCOUNT_DIR_ENV["claude"]
    elif _root_runs_trusted_codex(root.argv, codex_executable=codex_executable):
        account_env = _ACCOUNT_DIR_ENV["codex"]
    else:
        return None
    launch = newest_launch(
        database, cell_id=cell_id, session_id=session_id, generation=generation
    )
    if launch is None:
        return None
    if launch.seat_pid is not None and launch.seat_pid != root.pid:
        return None
    if root.cwd is None:
        return None
    canonical_cwd = _canonical_path(root.cwd)
    if canonical_cwd not in durable_lead_cwds(
        database, cell_id=cell_id, session_id=session_id
    ):
        return None
    expected_dirs = _profile_dirs(profile_dirs, profile_alias)
    if not expected_dirs:
        return None
    env = environ(root.pid)
    if env is None:
        return None
    configured = env.get(account_env)
    if configured is None:
        return None
    try:
        running_on = Path(configured).expanduser().resolve()
        same = any(
            running_on == expected.expanduser().resolve()
            for expected in expected_dirs
        )
    except OSError:
        return None
    if not same:
        return None
    if any(key in env for key in MAX_ROUTE_SCRUBBED_KEYS):
        return None
    return ProvenSeatRoot(root=root, launch=launch, cwd=canonical_cwd)


def freeze_seat_authority(
    database: Database,
    binding: CmuxBinding,
    *,
    root_probe: RootProbe = live_claude_root,
    profile_dirs: ProfileDirs | None = None,
    environ: EnvironReader = _default_environ,
    which: WhichResolver = _default_which,
) -> SeatAuthority | None:
    """Prove the exact managed seat behind ``binding`` from runtime state.

    Returns ``None`` (observe nothing) unless the binding, cell row,
    profile lease, active worker binding, and the single live ``claude``
    root process for the session (exact argv boundary) all agree, AND
    that root process is proven the exact current managed seat by
    :func:`prove_seat_root`, AND (unlike that shared proof, which
    tolerates an unassociated launch) a durable managed launch for
    this exact cell/session/generation already recorded a seat pid
    equal to the live root's pid (absent provenance refuses -- this
    caller only ever OBSERVES an already-proven seat, never writes the
    causal pid itself).

    Every axis is mandatory (Merger correction 9c9f9386 packet 1):
    there is no weaker proof for a caller that left ``profile_dirs``
    unwired -- such a sweep observes nothing.
    """

    if binding.role != "lead" or binding.state != "active":
        return None
    if (
        binding.cell_id is None
        or binding.session_id is None
        or binding.profile_alias is None
        or binding.project_key is None
    ):
        return None
    cell_id = str(binding.cell_id)
    session_id = str(binding.session_id)
    profile_alias = str(binding.profile_alias)
    project_key = str(binding.project_key)
    lane_role = str(binding.lane_role)

    cell = database.execute(
        "SELECT project_key, state, profile_alias, session_id, lane_role "
        "FROM project_cells WHERE cell_id = ?",
        (cell_id,),
    ).fetchone()
    if cell is None:
        return None
    if (
        str(cell["session_id"]) != session_id
        or str(cell["profile_alias"]) != profile_alias
        or str(cell["project_key"]) != project_key
        or str(cell["lane_role"]) != lane_role
        or str(cell["state"]) not in ("starting", "active", "handoff_required")
    ):
        return None
    lease = database.execute(
        "SELECT project_key, lane_role FROM profile_leases WHERE profile_alias = ?",
        (profile_alias,),
    ).fetchone()
    if lease is None or str(lease["project_key"]) != project_key:
        return None
    if str(lease["lane_role"]) != lane_role:
        return None
    worker = database.execute(
        "SELECT generation, session_id, profile_alias FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (cell_id,),
    ).fetchone()
    worker_generation: int | None = None
    package_hash: str | None = None
    if worker is not None:
        if (
            str(worker["session_id"]) != session_id
            or str(worker["profile_alias"]) != profile_alias
        ):
            return None
        worker_generation = int(worker["generation"])
        package = database.execute(
            "SELECT content_hash FROM seat_package_bindings "
            "WHERE seat_id = ? AND generation = ?",
            (cell_id, worker_generation),
        ).fetchone()
        package_hash = None if package is None else str(package["content_hash"])

    try:
        root = root_probe(session_id)
    except ClaudeRootAmbiguous:
        return None
    except Exception:
        return None
    if root is None:
        return None
    proven = prove_seat_root(
        database,
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
        generation=int(binding.generation),
        root=root,
        profile_dirs=profile_dirs,
        environ=environ,
        which=which,
    )
    # Full managed-provenance proof (Merger correction 9c9f9386 packet
    # 1): missing or foreign evidence on ANY per-process axis refuses
    # before any capacity or lifecycle effect; there is no weaker
    # fallback. This OBSERVING caller additionally requires the
    # launch's own seat pid to already, causally, be this root's --
    # :func:`prove_seat_root` only ever refuses a CONTRADICTING pid,
    # never an absent one, since a caller about to WRITE that pid for
    # the first time (``ChannelHub._associate_seat_pid_for_
    # registration``) needs exactly that tolerance.
    if proven is None or proven.launch.seat_pid is None:
        return None
    return SeatAuthority(
        binding_id=str(binding.binding_id),
        seat_generation=int(binding.generation),
        worker_generation=worker_generation,
        package_hash=package_hash,
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        cwd=proven.cwd,
        provider=FIRST_PARTY_MAX,
        model=_model_from_argv(root.argv),
        profile_alias=profile_alias,
        lane_role=lane_role,
        workspace_uuid=str(binding.workspace_uuid),
        surface_uuid=str(binding.surface_uuid),
        seat_pid=int(root.pid),
    )


class CmuxSeatCapacitySweep:
    """Per-tick observation of every live classic lead seat's terminal
    outcome, ingested through the existing capacity/rotation lifecycle.

    Fail-closed: ``ping()`` first; only active ``lead`` bindings proven
    by :func:`freeze_seat_authority` are read; the authority is
    re-frozen after the awaited screen read and must be identical or
    the read is discarded; the parsed outcome is handed to the
    identity-checked ingestion transition, which is replay-safe by
    evidence key; a control receipt records only a NEWLY recorded cap;
    a :class:`CmuxError` mid-pass ends the tick.
    """

    def __init__(
        self,
        *,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
        ingest: SeatCapacityIngest,
        database: Database,
        now: Callable[[], datetime] | None = None,
        root_probe: RootProbe = live_claude_root,
        profile_dirs: ProfileDirs | None = None,
        environ: EnvironReader = _default_environ,
        which: WhichResolver = _default_which,
    ) -> None:
        self._bindings = bindings
        self._port = port
        self._ingest = ingest
        self._database = database
        self._now = now or (lambda: datetime.now(UTC))
        self._root_probe = root_probe
        self._profile_dirs = profile_dirs
        self._environ = environ
        self._which = which

    async def tick(self) -> tuple[str, ...]:
        """Ingest every newly observed seat cap; return their cell ids."""

        try:
            await self._port.ping()
        except CmuxError:
            return ()
        recorded: list[str] = []
        try:
            for binding in self._bindings.active():
                if binding.role != "lead":
                    continue
                observation = await self.observe(binding)
                if observation is None:
                    continue
                if self._record(observation):
                    recorded.append(observation.authority.cell_id)
        except CmuxError:
            return tuple(recorded)
        return tuple(recorded)

    def _freeze(self, binding: CmuxBinding) -> SeatAuthority | None:
        return freeze_seat_authority(
            self._database,
            binding,
            root_probe=self._root_probe,
            profile_dirs=self._profile_dirs,
            environ=self._environ,
            which=self._which,
        )

    async def observe(self, binding: CmuxBinding) -> SeatCapacityObservation | None:
        """Freeze, read, re-freeze, parse: the one code-owned observation."""

        before = self._freeze(binding)
        if before is None:
            return None
        screen = await self._port.read_screen(
            binding.ref, lines=SEAT_CAPACITY_SCREEN_LINES
        )
        current = self._bindings.active_lead(before.cell_id)
        if current is None:
            return None
        after = self._freeze(current)
        if after != before:
            return None
        evidence = parse_seat_capacity_screen(str(screen))
        if evidence is None:
            return None
        observed_at = self._now()
        resets_at: datetime | None = None
        if evidence.limit_kind == "fable":
            try:
                resets_at = parse_limit_reset(evidence.line, now=observed_at)
            except ValueError:
                # Malformed or ambiguous reset evidence: fail closed.
                return None
        observation = SeatCapacityObservation(
            authority=before,
            limit_kind=evidence.limit_kind,
            line=evidence.line,
            resets_at=resets_at,
            observed_at=observed_at,
            evidence_key=evidence_key_for(
                before, limit_kind=evidence.limit_kind, line=evidence.line
            ),
        )

        return observation

    def _freeze_current(self, cell_id: str) -> SeatAuthority | None:
        current = self._bindings.active_lead(cell_id)
        return None if current is None else self._freeze(current)

    def _record(self, observation: SeatCapacityObservation) -> bool:
        authority = observation.authority
        try:
            outcome = self._ingest(
                observation,
                # Re-proven inside the mutation transaction: the exact
                # seat, process and generation must still be what was
                # frozen before the awaited screen read.
                reprove=lambda: self._freeze_current(authority.cell_id) == authority,
            )
        except ValueError:
            # Refused before effects: the authority no longer matches
            # the live cell (rebound, retired, foreign), or the family
            # is not ingested. Nothing was written; nothing to announce.
            return False
        return not bool(outcome.get("already_recorded"))
