"""Pure, read-only classification of managed-child liveness (INFRA-215).

Production defect (operator comment 32c114a8 on INFRA-215): a PR2 lead
session accumulated 13 ``lead_children`` rows in state ``started``
while only four agents were actually running -- seven were left over
from an earlier wave whose SubagentStop hooks never landed (a restart
or a legacy session). Stale ``started`` rows suppress replenishment
and misreport capacity, but the durable ledger
(``lead_children.LeadChildTracker``) has no way on its own to tell a
genuinely running child from an abandoned row.

This module supplies the missing, independently verifiable signal by
reading the artefacts Claude Code itself keeps for a lead session and
its subagents -- never by touching a live process:

* the lead's OWN transcript (``<projects_dir>/<slug>/<session_id>.jsonl``)
  carries completion notifications as ``<task-notification>`` text
  blocks once a child finishes, fails, or is killed;
* Claude Code keeps each subagent's own transcript and metadata under
  ``<projects_dir>/<slug>/<session_id>/subagents/`` --
  ``agent-<agent_id>.jsonl`` (mtime is the child's last activity) and
  ``agent-<agent_id>.meta.json`` (no status field, but carries the
  ``toolUseId`` the notification path also surfaces).

Nothing here opens a database connection or writes anything; it only
classifies one child id against these artefacts at a moment in time
(``observe``'s ``now``). :mod:`hermes_orchestrator.lead_children` is
the only caller that turns an observation into a durable transition.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from hermes_orchestrator.transcript_lines import iter_lines

Status = Literal["completed", "failed", "live", "inactive", "unknown"]

# INFRA-363 (Merger correction bef911b4, P1): ``status == "unknown"``
# collapses two very different situations that a caller settling stale
# rows must NEVER treat alike -- this distinguishes them so
# ``LeadChildTracker.reconcile_stale_children`` can apply its
# age-based ``legacy:no-artefacts`` cleanup ONLY to genuinely absent
# evidence, never to evidence that exists but cannot (yet, or ever)
# be attributed to the current execution:
#
# * ``"no_artefacts"``: no notification, no subagent transcript, no
#   meta.json -- nothing about this child exists at all. The ONLY kind
#   eligible for age-based legacy cleanup.
# * ``"unattributable"``: a notification exists but cannot be proven
#   either the current execution's own terminal outcome or provably
#   historical -- a cross-child id collision, a missing/malformed
#   timestamp, a mismatched bound id with no timing proof, or a
#   current-uncertain (at-or-after-start) identity. More evidence (a
#   later, decisive notification) could still resolve this; ageing the
#   row alone never does.
# * ``"historical_artefact"`` (Merger correction bef911b4, P2): a
#   subagent transcript exists but its mtime does NOT postdate the
#   current execution's own ``started_at`` -- a leftover artefact from
#   an EARLIER execution of the same child, never proof this execution
#   is inactive or dead. Ageing the row never resolves this either --
#   only a fresh artefact (or a decisive notification) can.
UnknownKind = Literal["no_artefacts", "unattributable", "historical_artefact"]

# A completion notification is a self-contained text block; JSONL never
# puts a real newline inside one record, so DOTALL is a safety margin,
# not a requirement.
_NOTIFICATION_RE = re.compile(
    r"<task-notification>(?P<body>.*?)</task-notification>", re.DOTALL
)
_TASK_ID_RE = re.compile(r"<task-id>(.*?)</task-id>", re.DOTALL)
_STATUS_RE = re.compile(r"<status>(.*?)</status>", re.DOTALL)
_TOOL_USE_ID_RE = re.compile(r"<tool-use-id>(.*?)</tool-use-id>", re.DOTALL)

# killed collapses into "failed": either way the child is not coming
# back, and the ledger only distinguishes settled-ok from settled-bad.
_NOTIFICATION_OUTCOME = {
    "completed": "completed",
    "failed": "failed",
    "killed": "failed",
}

# INFRA-378 P3: the producer's own canonical agent-id syntax (filename
# stems and ``parentAgentId`` alike, verified against a live capture of
# 90 agents under one session's ``subagents/``): exactly 17 lowercase
# hex characters. Used to validate ``parentAgentId`` BEFORE it is ever
# interpolated into a path -- a value that fails this can never
# construct or claim a transcript path, however it is spelled.
_AGENT_ID_RE = re.compile(r"^[0-9a-f]{17}$")
_AGENT_JSONL_RE = re.compile(r"^agent-([0-9a-f]{17})\.jsonl$")

# INFRA-378 P3, tightened by Packet 2: the sentinel
# :meth:`ChildEvidence._nested_declared_parent` returns for a meta.json
# that is PRESENT but could not be read, could not be parsed as JSON,
# parsed to something other than a JSON object, or DECLARES nesting (a
# non-blank ``parentAgentId``) but fails the producer's own required
# invariants (``spawnDepth`` an int > 1, ``parentAgentId`` canonical,
# ``isFork`` absent or exactly ``True``) -- distinct from ``None``
# (the meta.json is genuinely ABSENT, or it parses cleanly as an
# object with no ``parentAgentId`` key at all -- a genuinely ordinary,
# unnested child in either case). Never treated as ordinary: a caller
# seeing this sentinel holds the child unknown/unattributable, and
# never constructs a path from the unvalidated value.
_INVALID_NESTED_META = object()

# Sentinel distinguishing "never read/attempted" from a cached ``None``
# result inside :meth:`ChildEvidence`'s optional read cache.
_UNSET = object()


def _read_text(path: Path) -> str:
    """The one place this module reads a SMALL file's whole text from
    disk (INFRA-378 P5) -- only ``agent-<id>.meta.json`` documents ever
    come through here. A transcript (``*.jsonl``) is never read whole:
    it streams through :func:`_iter_lines` instead (INFRA-612). Every
    read funnels through one of these two functions (or
    :func:`_list_directory` for a directory listing) so a test's
    call-through spy can observe, count, or intercept every read.
    Raises exactly like ``Path.read_text(errors="replace")`` --
    ``FileNotFoundError`` for a missing path, any other ``OSError`` for
    an existing-but-unreadable one."""

    return path.read_text(errors="replace")


# INFRA-612: the byte markers a line must contain to be worth decoding
# at all. A lead transcript is 30-120 MB of mostly tool traffic; only
# the rare notification and launch-result lines carry evidence, so every
# other line is dropped as raw bytes, never decoded or parsed.
_NOTIFICATION_NEEDLES: tuple[bytes, ...] = (b"<task-notification>",)
_LAUNCH_NEEDLES: tuple[bytes, ...] = (b"toolUseResult",)
_PARENT_NEEDLES: tuple[bytes, ...] = _NOTIFICATION_NEEDLES + _LAUNCH_NEEDLES


def _iter_lines(path: Path, needles: tuple[bytes, ...] = ()) -> Iterator[str]:
    """Stream a transcript one line at a time (INFRA-612).

    The one place this module reads a TRANSCRIPT from disk -- see
    :func:`hermes_orchestrator.transcript_lines.iter_lines`. A lead
    transcript reaches 120 MB and a session keeps up to ~1,000 subagent
    transcripts beside it; reading one whole (``read_text``,
    ``splitlines``, a list of every line) cost the ``child-stop`` hook
    4-5 GB RSS per invocation. This never holds more than one line.

    Lines are exactly the non-blank ones the old
    ``read_text(errors="replace").splitlines()`` produced. With
    ``needles``, a line carrying none of them is dropped as raw bytes,
    never decoded. The file opens EAGERLY: a missing path raises
    ``FileNotFoundError`` and an unreadable one any other ``OSError``
    at call time, exactly like :func:`_read_text`; a read error part
    way through raises from the iteration, and every caller treats
    that as the whole file unreadable, never as a partial scan.
    """

    return iter_lines(path, needles)


def _list_directory(path: Path) -> tuple[str, ...]:
    """The one place this module lists a directory's entries
    (INFRA-378 P5) -- see :func:`_read_text`. Returns entry NAMES only,
    sorted; raises exactly like ``os.listdir``."""

    return tuple(sorted(os.listdir(path)))


def format_age(delta: timedelta) -> str:
    """Render a non-negative duration as a compact ``<h>h<mm>m`` (or
    ``<m>m`` when under an hour) string -- the one age format shared by
    every evidence string and every reconciliation reason so the two
    are always describing the same measurement."""

    total_seconds = max(0, int(delta.total_seconds()))
    hours, remainder = divmod(total_seconds, 3600)
    minutes = remainder // 60
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m"


Envelope = Literal["transcript", "native"]


LineSource = Callable[[Path, tuple[bytes, ...]], Iterable[str]]


def _default_lines(path: Path, needles: tuple[bytes, ...]) -> Iterable[str]:
    """Late-bound :func:`_iter_lines` -- a test's spy on the module
    attribute is honoured by every scan's default line source."""

    return _iter_lines(path, needles)


def _scan_notification_text(
    lines: Iterable[str], *, envelope: Envelope
) -> Iterator[tuple[str, datetime | None]]:
    """Every ``(body, recorded_at)`` a transcript's lines carry for a
    ``<task-notification>``, scoped by ``envelope`` (INFRA-378 P4) --
    the ONE place every notification scanner in this module extracts a
    notification's body text, shared so root and nested scanning can
    never silently diverge into two parsers.

    * ``"transcript"`` (the default -- every existing, unchanged root
      -lead-transcript caller): the original, deliberately permissive
      behaviour -- any line containing the literal substring
      ``"<task-notification>"`` is regex-scanned for the tag pair
      directly in its own raw line text, whatever JSON shape (or
      non-JSON at all) the line is. This is the LEGACY contract every
      existing root-transcript test already relies on and is
      unchanged.
    * ``"native"`` (INFRA-378 P4, nested-parent transcripts ONLY): a
      real captured nested-parent terminal receipt is one of exactly
      TWO genuine JSON envelopes (both verified against the live
      capture) -- anything else, however literally it contains the tag
      text, contributes NOTHING:

      1. the ``attachment`` envelope -- top-level ``type`` is
         ``"attachment"``, whose ``attachment`` object's own ``type``
         is ``"queued_command"`` and whose ``commandMode`` is exactly
         ``"task-notification"``, with the notification body in
         ``attachment["prompt"]`` -- never in the raw line at large.
         Recorded time prefers the attachment's own ``timestamp``,
         falling back to the record's top-level one.
      2. the ``user``/``isMeta`` envelope -- top-level ``type`` is
         ``"user"``, top-level ``isMeta`` is exactly ``True``, and
         ``origin`` is an object whose ``kind`` is exactly
         ``"task-notification"``, with the notification body as a
         PLAIN STRING in ``message["content"]`` (never a content-block
         list -- that is the ordinary chat-message shape, contributing
         nothing here). Recorded time is the record's top-level
         ``timestamp`` (this envelope carries no other one).

      Assistant text, a ``tool_result`` block, quoted user prose, a
      ``user`` record missing ``isMeta``/``origin.kind``, or an
      ``attachment`` with a DIFFERENT ``commandMode`` all contribute
      NOTHING, even when they contain the literal tag text verbatim:
      only these two exact envelopes are evidence.

    INFRA-612: consumes ``lines`` lazily and yields as it goes -- never
    a list of every line, never the whole transcript at once.
    """

    for line in lines:
        if "<task-notification>" not in line:
            continue
        if envelope == "native":
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            yield from _native_notification_bodies(record)
            continue
        # envelope == "transcript": the original, permissive behaviour.
        recorded_at = None
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            record = None
        if isinstance(record, dict):
            recorded_at = _parse_notification_timestamp(record.get("timestamp"))
        try:
            matches = [
                (match.group("body"), recorded_at)
                for match in _NOTIFICATION_RE.finditer(line)
            ]
        except Exception:
            continue
        yield from matches


def _native_notification_bodies(
    record: dict,
) -> list[tuple[str, datetime | None]]:
    """Every ``(body, recorded_at)`` ONE already-parsed native-envelope
    JSON record carries (INFRA-378 Packet 3) -- the exact ``"native"``
    envelope rule :func:`_scan_notification_text` documents, factored
    out so :func:`_index_parent_transcript` can derive the identical
    notification index from a record it already parsed for OTHER
    purposes (a launch-result check), never re-parsing the same line's
    JSON a second time. Returns ``[]`` for a record that is neither
    genuine envelope, exactly as :func:`_scan_notification_text`'s
    native branch already tolerates."""

    prompt: str | None = None
    recorded_at: datetime | None = None
    if record.get("type") == "attachment":
        attachment = record.get("attachment")
        if not isinstance(attachment, dict):
            return []
        if (
            attachment.get("type") != "queued_command"
            or attachment.get("commandMode") != "task-notification"
        ):
            return []
        candidate = attachment.get("prompt")
        if not isinstance(candidate, str) or ("<task-notification>" not in candidate):
            return []
        prompt = candidate
        recorded_at = _parse_notification_timestamp(
            attachment.get("timestamp")
        ) or _parse_notification_timestamp(record.get("timestamp"))
    elif (
        record.get("type") == "user"
        and record.get("isMeta") is True
        and isinstance(record.get("origin"), dict)
        and record["origin"].get("kind") == "task-notification"
    ):
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or ("<task-notification>" not in content):
            return []
        prompt = content
        recorded_at = _parse_notification_timestamp(record.get("timestamp"))
    else:
        return []
    results: list[tuple[str, datetime | None]] = []
    try:
        for match in _NOTIFICATION_RE.finditer(prompt):
            results.append((match.group("body"), recorded_at))
    except Exception:
        return []
    return results


def _notification_record_from_body(
    body: str, recorded_at: datetime | None
) -> tuple[str, NotificationRecord] | None:
    """Parse ONE notification body into ``(child_id, NotificationRecord)``,
    or ``None`` for a body missing its required ``<task-id>``/``<status>``
    tags or naming an unrecognized status (INFRA-378 Packet 3) -- the
    exact per-body parse :func:`scan_notification_records` performs,
    factored out so :func:`_index_parent_transcript` shares the
    identical rule rather than a second, independently maintained
    copy."""

    try:
        task_id_match = _TASK_ID_RE.search(body)
        status_match = _STATUS_RE.search(body)
        if task_id_match is None or status_match is None:
            return None
        child_id = task_id_match.group(1).strip()
        outcome = _NOTIFICATION_OUTCOME.get(status_match.group(1).strip().lower())
        if not child_id or outcome is None:
            return None
        tool_use_match = _TOOL_USE_ID_RE.search(body)
        tool_use_id = (
            tool_use_match.group(1).strip() if tool_use_match is not None else None
        ) or None
        return child_id, NotificationRecord(
            status=outcome,
            tool_use_id=tool_use_id,
            recorded_at=recorded_at,
            body=body.strip(),
        )
    except Exception:
        # Malformed content must never abort a scan; the caller treats
        # this exactly as if the body carried no evidence at all.
        return None


def scan_notifications(
    transcript_path: Path,
    *,
    envelope: Envelope = "transcript",
    _lines: LineSource = _default_lines,
) -> dict[str, tuple[str, str | None]]:
    """Scan a lead transcript for ``<task-notification>`` blocks.

    Returns ``child_id -> (status, tool_use_id)`` for every
    notification found, mapping ``completed``/``failed``/``killed`` to
    ``"completed"``/``"failed"``. Nothing beyond the status token and
    the tool-use id is ever retained -- the rest of the notification
    (and everything else in the transcript) is discarded as soon as
    it's read. A missing file, an unreadable line, or a line with no
    well-formed notification block is tolerated silently; a later
    notification for the same child in the file wins, since a lead
    only ever re-sends the same terminal outcome.

    This last-status-wins collapse is exactly right for THIS
    function's one job -- :class:`ChildEvidence` uses it purely to
    classify "is this child alive right now", where only the newest
    status matters. It is exactly wrong for binding evidence: Sol
    correction 6fab3b62 (reviewing a189e50) found that a child with
    two notifications naming DIFFERENT tool-use-ids had the earlier
    one silently discarded here, so a genuine conflict never reached
    :meth:`LeadChildTracker.bind_invocations`, which is the only place
    allowed to call it ambiguous. Binding callers must use
    :func:`scan_notification_invocations` instead, which keeps every
    distinct tool-use-id per child rather than only the last.
    """

    result: dict[str, tuple[str, str | None]] = {}
    try:
        lines = _lines(transcript_path, _NOTIFICATION_NEEDLES)
        for body, _recorded_at in _scan_notification_text(
            lines, envelope=envelope
        ):
            entry = _last_status_entry(body)
            if entry is not None:
                result[entry[0]] = entry[1]
    except OSError:
        return {}
    return result


def _last_status_entry(
    body: str,
) -> tuple[str, tuple[str, str | None]] | None:
    """ONE notification body as :func:`scan_notifications` keeps it --
    ``(child_id, (status, tool_use_id))``, or ``None`` for a body with
    no evidence. Factored out (INFRA-612) so the one-pass root index
    applies the identical rule."""

    try:
        task_id_match = _TASK_ID_RE.search(body)
        status_match = _STATUS_RE.search(body)
        if task_id_match is None or status_match is None:
            return None
        child_id = task_id_match.group(1).strip()
        outcome = _NOTIFICATION_OUTCOME.get(status_match.group(1).strip().lower())
        if not child_id or outcome is None:
            return None
        tool_use_match = _TOOL_USE_ID_RE.search(body)
        tool_use_id = (
            tool_use_match.group(1).strip() if tool_use_match is not None else None
        )
        return child_id, (outcome, tool_use_id)
    except Exception:
        # Malformed content must never abort the scan; the child
        # simply carries no notification evidence.
        return None


def _parse_notification_timestamp(value: object) -> datetime | None:
    """Best-effort epoch-aware parse of a JSONL record's own top-level
    ``timestamp`` field (INFRA-363).

    Anything absent, non-string, blank, naive (no UTC offset at all --
    a bare local-looking string this module refuses to guess a zone
    for) or otherwise unparsable is treated as malformed and returns
    ``None``, exactly the conservative posture
    :func:`scan_notification_records` and :meth:`ChildEvidence.observe`
    both require: a timestamp this module cannot trust is the same as
    no timestamp at all, never raises.
    """

    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


@dataclass(frozen=True, slots=True)
class NotificationRecord:
    """One ``<task-notification>`` occurrence for a child, exactly as
    written -- never collapsed against any other notification for the
    same child (INFRA-363, unlike :func:`scan_notifications`'s
    deliberate last-status-wins collapse for liveness).

    ``body`` is the raw text between the ``<task-notification>`` tags
    (INFRA-363 corrective review, Root/PR2 Helper counterexample): an
    IDENTITY-LESS notification (``tool_use_id is None``) carries no
    invocation id to group repeats of the SAME occurrence under, so
    :func:`_group_child_notifications` groups those by ``(status,
    body)`` instead -- a genuinely later, DIFFERENT identity-less
    notification (different content) is never merged with an earlier,
    unrelated one."""

    status: Status
    tool_use_id: str | None
    recorded_at: datetime | None
    body: str = ""


def scan_notification_records(
    transcript_path: Path,
    *,
    envelope: Envelope = "transcript",
    _lines: LineSource = _default_lines,
) -> dict[str, tuple[NotificationRecord, ...]] | None:
    """Every ``<task-notification>`` a transcript carries per child, in
    transcript order, with nothing collapsed (INFRA-363).

    Companion to :func:`scan_notifications` (last-status-wins, for
    liveness) and :func:`scan_notification_invocations` (every
    DISTINCT tool-use-id, for binding ambiguity): this keeps EVERY
    occurrence, including exact repeats, because
    :meth:`ChildEvidence.observe`'s current-execution attribution
    (correction following INFRA-359, closing the INFRA-363 regression)
    must weigh a notification's OWN recorded time against the
    currently open execution's ``started_at`` -- collapsing to only
    the last status, or only the distinct tool-use-ids, would discard
    exactly the timing evidence that distinguishes a genuinely current
    completion from a historical one carried over from an earlier
    execution of the same child.

    ``recorded_at`` is parsed from the JSONL record's OWN top-level
    ``timestamp`` field (:func:`_parse_notification_timestamp`) -- the
    line's ``queue-operation`` and echoed ``user`` shapes both carry
    one on a real transcript -- and is ``None`` whenever that field is
    absent, non-string, blank, naive, or otherwise unparsable. A line
    that is not valid JSON at all still yields its notification(s),
    with ``recorded_at=None``: exactly the same tolerant, never-raise
    posture :func:`scan_notifications` already documents.

    Merger correction 0fdf2dad: a MISSING transcript (``FileNotFoundError``
    -- there is genuinely nothing to scan) and an EXISTING transcript
    this call could not READ (``PermissionError``, ``IsADirectoryError``,
    or any other ``OSError`` once the path is known to exist -- e.g. a
    ``chmod 000`` file, or a directory left in place of one) are NOT
    the same evidence and must never collapse to the identical ``{}``:
    the former returns ``{}`` (a genuinely empty, successful scan --
    legitimate ``"no_artefacts"`` evidence); the latter returns
    ``None`` (the scan is UNAVAILABLE, not empty -- :meth:`ChildEvidence
    .observe` maps this to present-but-unattributable, never absence).

    Returns ``child_id -> (NotificationRecord, ...)``, ``{}`` when the
    transcript genuinely does not exist, or ``None`` when it exists but
    could not be read.
    """

    result: dict[str, list[NotificationRecord]] = {}
    try:
        lines = _lines(transcript_path, _NOTIFICATION_NEEDLES)
        for body, recorded_at in _scan_notification_text(
            lines, envelope=envelope
        ):
            entry = _notification_record_from_body(body, recorded_at)
            if entry is None:
                continue
            child_id, notification_record = entry
            result.setdefault(child_id, []).append(notification_record)
    except FileNotFoundError:
        # ``open`` also raises this for a dangling symlink.  The
        # directory entry is still present evidence, so only an absent
        # lexical path is a successful empty scan.
        return None if os.path.lexists(transcript_path) else {}
    except OSError:
        return None
    return {child_id: tuple(records) for child_id, records in result.items()}


def scan_notification_invocations(
    transcript_path: Path,
    *,
    envelope: Envelope = "transcript",
    _lines: LineSource = _default_lines,
) -> dict[str, set[str]]:
    """Every distinct ``tool-use-id`` a notification ever named per child.

    INFRA-322 (Sol correction 6fab3b62, reviewing a189e50): the
    binding-evidence counterpart to :func:`scan_notifications`, which
    exists ONLY to answer "is this child alive right now" and so
    deliberately keeps just the last status/tool-use-id pair seen for
    a child -- correct for liveness, but it silently drops an earlier,
    DIFFERENT tool-use-id the same transcript also evidenced. Two
    notifications for one child naming ``toolu_A`` then ``toolu_B``
    is contradictory evidence that :meth:`LeadChildTracker
    .bind_invocations` must see and classify ambiguous; a last-wins
    scan hands it only ``toolu_B`` and the contradiction never
    surfaces. This function uses the identical tolerant line-by-line
    parsing as :func:`scan_notifications` (same regexes, same
    silently-skipped malformed lines) but retains nothing beyond the
    ``task-id`` -> ``tool-use-id`` pair, and keeps EVERY distinct
    tool-use-id per task-id rather than only the last, exactly as
    :func:`scan_launch_results` already does for launch evidence.
    Returns ``child_id -> {tool_use_id, ...}``.
    """

    result: dict[str, set[str]] = {}
    try:
        lines = _lines(transcript_path, _NOTIFICATION_NEEDLES)
        for body, _recorded_at in _scan_notification_text(
            lines, envelope=envelope
        ):
            entry = _last_status_entry(body)
            if entry is None:
                continue
            child_id, (_outcome, tool_use_id) = entry
            if tool_use_id:
                result.setdefault(child_id, set()).add(tool_use_id)
    except OSError:
        return {}
    return result


def scan_launch_results(
    transcript_path: Path,
    *,
    _lines: LineSource = _default_lines,
) -> dict[str, set[str]]:
    """Scan a lead transcript for Agent-launch ``tool_result`` records.

    INFRA-322 (Sol correction 8e5d1413): every Agent launch leaves a
    ``type: "user"`` record whose top-level ``toolUseResult`` object
    carries the lifecycle ``agentId`` and whose ``message.content``
    carries a ``tool_result`` block naming the launching PreToolUse
    ``tool_use_id`` -- the one evidenced binding between the two
    namespaces this module's docstring distinguishes. Returns
    ``agent_id -> {tool_use_id, ...}``.

    A plain ``dict[str, str]`` ("latest wins") would silently discard
    a later, DIFFERENT tool_use_id for the same agent id -- exactly
    the kind of silent resolution Sol's finding forbids. This scan
    therefore returns ``dict[str, set[str]]`` instead: every distinct
    tool_use_id observed for an agent id is kept as a candidate, so a
    genuine conflict survives to :meth:`LeadChildTracker
    .bind_invocations`, which is the one place empowered to call it
    ambiguous rather than guessing here. In the ordinary case a launch
    produces exactly one ``tool_result`` for its agent id, so the set
    has exactly one member.

    Tolerates a malformed or unreadable line/file exactly like
    :func:`scan_notifications`: a missing file, bad JSON, or a record
    missing either half of the pair is skipped, never raised.
    """

    result: dict[str, set[str]] = {}
    try:
        for line in _lines(transcript_path, _LAUNCH_NEEDLES):
            if "toolUseResult" not in line or "tool_result" not in line:
                continue
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            for agent_id, tool_use_id in _launch_result_entries(record):
                result.setdefault(agent_id, set()).add(tool_use_id)
    except OSError:
        return {}
    return result


def _launch_result_entries(record: dict) -> list[tuple[str, str]]:
    """Every ``(agent_id, tool_use_id)`` pair ONE already-parsed JSONL
    record's own ``toolUseResult``/``tool_result`` shape names
    (INFRA-378 Packet 3) -- the exact extraction
    :func:`scan_launch_results` performs per matching line, factored out
    so :func:`_index_parent_transcript` can derive the identical launch
    index from a record it already parsed for OTHER purposes (a native
    notification check), never re-parsing the same line's JSON a
    second time."""

    entries: list[tuple[str, str]] = []
    tool_use_result = record.get("toolUseResult")
    if not isinstance(tool_use_result, dict):
        return entries
    agent_id = tool_use_result.get("agentId")
    if not isinstance(agent_id, str) or not agent_id.strip():
        return entries
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return entries
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        tool_use_id = block.get("tool_use_id")
        if isinstance(tool_use_id, str) and tool_use_id.strip():
            entries.append((agent_id.strip(), tool_use_id.strip()))
    return entries


def scan_invocation_bindings(transcript_path: Path) -> dict[str, set[str]]:
    """Every invocation-id candidate this transcript evidences per child.

    Merges :func:`scan_launch_results` (source ``launch_result``) with
    :func:`scan_notification_invocations` (source ``notification``)
    into one ``child_id -> {tool_use_id, ...}`` map, losing provenance
    in the process -- a caller that must journal which source produced
    which binding (the CLI producer wiring,
    :meth:`LeadChildTracker.bind_invocations`'s ``source`` argument)
    calls the two scans separately instead; this merged view exists
    for callers (and tests) that only need "what tool_use_ids has this
    transcript ever evidenced for this child", regardless of source.

    INFRA-322 (Sol correction 6fab3b62): this merges with
    :func:`scan_notification_invocations`, NOT :func:`scan_notifications`
    -- the latter is last-status-wins for liveness and would silently
    drop a conflicting earlier tool-use-id, exactly the loss this
    function exists to avoid.
    """

    bindings: dict[str, set[str]] = {}
    for child_id, tool_use_ids in scan_launch_results(transcript_path).items():
        bindings.setdefault(child_id, set()).update(tool_use_ids)
    for child_id, tool_use_ids in scan_notification_invocations(
        transcript_path
    ).items():
        bindings.setdefault(child_id, set()).update(tool_use_ids)
    return bindings


@dataclass(frozen=True, slots=True)
class _ParentTranscriptIndex:
    """Both indexes ONE nested-parent transcript's own text yields,
    derived from a SINGLE traversal (INFRA-378 Packet 3): the launch
    -result index (:func:`scan_launch_results`'s exact shape) and the
    NATIVE notification-record index (:func:`scan_notification_records`
    with ``envelope="native"``'s exact shape). Before this,
    :meth:`ChildEvidence._nested_claimants_full` and
    :meth:`ChildEvidence.observe`/``nested_evidence`` each ran their OWN
    independent full parse of the identical cached text -- one parent
    transcript consulted by several children still cost two complete
    passes over it, never one."""

    launch_results: dict[str, frozenset[str]]
    notification_records: dict[str, tuple[NotificationRecord, ...]]
    # INFRA-612: ``False`` when the transcript could not be opened or
    # read through (missing, dangling, or unreadable) -- both indexes
    # are then empty. Replaces the raw-text probe
    # :meth:`ChildEvidence._resolve_nested_claim` used to make.
    readable: bool = True


def _parent_index_from_path(
    path: Path, lines: LineSource
) -> _ParentTranscriptIndex:
    """:func:`_index_parent_transcript` over a streamed path (INFRA-612):
    a missing or unreadable transcript -- at open or part way through --
    is an empty, ``readable=False`` index, never a partial one."""

    try:
        return _index_parent_transcript(lines(path, _PARENT_NEEDLES))
    except OSError:
        return _ParentTranscriptIndex(
            launch_results={}, notification_records={}, readable=False
        )


@dataclass(frozen=True, slots=True)
class _RootTranscriptIndex:
    """Everything :class:`ChildEvidence` ever needs from the ROOT lead
    transcript, derived from ONE streamed traversal (INFRA-612): the
    last-status-wins view (:func:`scan_notifications`) and the full
    per-child record view (:func:`scan_notification_records`). Before
    this, a snapshot cached the transcript's whole TEXT and each view
    re-split it -- 120 MB of text plus a list of every line, per hook
    invocation."""

    last_status: dict[str, tuple[str, str | None]]
    # ``None`` exactly when :func:`scan_notification_records` would
    # return ``None`` (present but unreadable).
    records: dict[str, tuple[NotificationRecord, ...]] | None


def _root_index_from_path(path: Path, lines: LineSource) -> _RootTranscriptIndex:
    last: dict[str, tuple[str, str | None]] = {}
    records: dict[str, list[NotificationRecord]] = {}
    try:
        stream = lines(path, _NOTIFICATION_NEEDLES)
        for body, recorded_at in _scan_notification_text(
            stream, envelope="transcript"
        ):
            status_entry = _last_status_entry(body)
            if status_entry is not None:
                last[status_entry[0]] = status_entry[1]
            record_entry = _notification_record_from_body(body, recorded_at)
            if record_entry is not None:
                records.setdefault(record_entry[0], []).append(record_entry[1])
    except FileNotFoundError:
        return _RootTranscriptIndex(
            last_status={},
            records=None if os.path.lexists(path) else {},
        )
    except OSError:
        return _RootTranscriptIndex(last_status={}, records=None)
    return _RootTranscriptIndex(
        last_status=last,
        records={child_id: tuple(found) for child_id, found in records.items()},
    )


def _index_parent_transcript(lines: Iterable[str]) -> _ParentTranscriptIndex:
    """Parse a nested parent's own transcript text exactly ONCE
    (INFRA-378 Packet 3): every physical line is handed to
    ``json.loads`` at most once, and the resulting record (when it
    parses as a JSON object) is checked for BOTH a launch-result shape
    (:func:`_launch_result_entries`) and a native notification shape
    (:func:`_native_notification_bodies`) -- never two separate
    per-line loops, each with its own ``json.loads`` call, over the
    same text. A line that fails to parse, or parses to something
    other than a JSON object, contributes to neither index, exactly as
    :func:`scan_launch_results` and :func:`scan_notification_records`
    already tolerate independently.

    INFRA-612: ``lines`` is consumed lazily (a streamed transcript),
    never materialised."""

    launch: dict[str, set[str]] = {}
    notifications: dict[str, list[NotificationRecord]] = {}
    for line in lines:
        has_launch = "toolUseResult" in line and "tool_result" in line
        has_notification = "<task-notification>" in line
        if not has_launch and not has_notification:
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        if has_launch:
            for agent_id, tool_use_id in _launch_result_entries(record):
                launch.setdefault(agent_id, set()).add(tool_use_id)
        if not has_notification:
            continue
        for body, recorded_at in _native_notification_bodies(record):
            entry = _notification_record_from_body(body, recorded_at)
            if entry is None:
                continue
            child_id, notification_record = entry
            notifications.setdefault(child_id, []).append(notification_record)
    return _ParentTranscriptIndex(
        launch_results={
            agent_id: frozenset(tool_use_ids)
            for agent_id, tool_use_ids in launch.items()
        },
        notification_records={
            child_id: tuple(records) for child_id, records in notifications.items()
        },
    )


def spawn_tool_use_id(
    agent_transcript_path: Path | str | None,
    *,
    _read: Callable[[Path], str] = _read_text,
) -> str | None:
    """The PreToolUse ``Agent`` invocation that spawned this execution,
    read from the sibling ``agent-<agent_id>.meta.json`` Claude Code
    writes beside ``agent_transcript_path`` (field ``toolUseId``).

    INFRA-359 correction d1dc74cc (section 7.1 of
    ``docs/infra-359-active-workers.md``): the SubagentStart payload
    carries no invocation id at all, but the agent's OWN metadata file
    -- captured real-producer shape in
    ``tests/fixtures/native_subagent_hooks/agent-<agent_id>.meta.json``
    -- names the spawning ``tool_use_id`` exactly. This is the ONE
    identity :meth:`~hermes_orchestrator.lead_children.LeadChildTracker
    .child_started` carries into execution creation (or replay
    detection) BEFORE any row is touched, closing the defect where an
    identically replayed SubagentStart was indistinguishable from a
    genuine restart and manufactured a ghost execution.

    ``agent_transcript_path`` is the SAME path a SubagentStop payload's
    ``agent_transcript_path`` field names (``.../subagents/agent-
    <agent_id>.jsonl``); the sibling meta file replaces its suffix with
    ``.meta.json``. Returns ``None`` on ANY absence or malformation --
    a missing path, a missing or unreadable file, invalid JSON, a
    non-object document, or a missing/non-string/blank ``toolUseId`` --
    never raises. This is read-only evidence classification, exactly
    like the rest of this module: it never opens a database connection
    and never writes anything.
    """

    if agent_transcript_path is None:
        return None
    try:
        path = Path(agent_transcript_path)
        meta_path = path.with_suffix(".meta.json")
        meta = json.loads(_read(meta_path))
    except Exception:
        return None
    if not isinstance(meta, dict):
        return None
    tool_use_id = meta.get("toolUseId")
    if isinstance(tool_use_id, str) and tool_use_id.strip():
        return tool_use_id.strip()
    return None


@dataclass(frozen=True, slots=True)
class CurrentExecution:
    """The caller's own durable identity for a child's CURRENTLY OPEN
    execution (INFRA-363), threaded into :meth:`ChildEvidence.observe`
    so it can tell a notification that is this execution's own
    terminal outcome apart from one carried over from an earlier
    execution of the SAME child id.

    ``tool_use_id`` is the execution's bound invocation id, or
    ``None`` when it was opened unbound (correction 138928fb, section
    8.3: a resume whose spawn id could not be trusted). ``started_at``
    is this execution's own start time -- epoch-aware, or ``None``
    when the caller cannot parse its own durable record, in which case
    an unbound execution can never be proven current by timestamp
    either (conservative: falls to ``"unknown"``, never a guess).
    """

    execution: int
    started_at: datetime | None
    tool_use_id: str | None


@dataclass(frozen=True, slots=True)
class _NotificationGroup:
    """Every :class:`NotificationRecord` a transcript carries for ONE
    invocation identity of a child (INFRA-363 corrective review, Root
    /PR2 Helper counterexample): the SAME completion notification can
    appear more than once (a ``queue-operation`` record and its echoed
    ``user`` record, or a genuinely resent notification for a resumed
    agent) -- attribution must reason about the identity's EARLIEST
    occurrence, never an individual echo in isolation, or a later echo
    recorded after the current execution started can look ambiguous
    even though the identity's true origin plainly predates it.

    INFRA-363 pre-submission critique (Root/Merger counterexample):
    grouping applies ONLY to records that share a REAL ``tool_use_id``
    -- a true invocation identity whose echoes are provably the SAME
    occurrence. An identity-less record (``tool_use_id is None``)
    proves nothing about being the same occurrence as another
    identity-less record merely by matching status or body text --
    content equality is not execution identity, and an ancient
    identity-less completion grouped with a genuinely later,
    independent identity-less completion would let the ancient one's
    earlier timestamp wrongly clear the later one as historical too.
    Every identity-less record is therefore its OWN singleton group,
    classified purely on its own ``recorded_at``."""

    tool_use_id: str | None
    status: Status
    records: tuple[NotificationRecord, ...]


def _group_child_notifications(
    own_records: tuple[NotificationRecord, ...],
) -> list[_NotificationGroup]:
    """Group ``own_records`` by invocation identity (INFRA-363; see
    :class:`_NotificationGroup`): records sharing a real ``tool_use_id``
    are one group, keyed by that id; an identity-less record is never
    merged with any other record, real-id or identity-less alike --
    each gets its own singleton group, keyed by its position, so two
    identity-less notifications (even with textually IDENTICAL bodies)
    are always classified independently."""

    order: list[object] = []
    buckets: dict[object, list[NotificationRecord]] = {}
    for index, record in enumerate(own_records):
        # A real tool_use_id groups every echo of that SAME invocation
        # together; an identity-less record gets a unique key (its own
        # position) so it is NEVER merged with another identity-less
        # record, whatever their status or body text.
        key: object = (
            ("id", record.tool_use_id)
            if record.tool_use_id is not None
            else ("legacy", index)
        )
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(record)
    return [
        _NotificationGroup(
            tool_use_id=buckets[key][0].tool_use_id,
            status=buckets[key][-1].status,
            records=tuple(buckets[key]),
        )
        for key in order
    ]


# The one ``"unknown"`` reason :func:`_classify_notification_group`
# gives for a well-formed, uncontested identity whose earliest recorded
# time is at or after the current execution's own start (INFRA-589):
# kept as a named constant so :meth:`ChildEvidence
# ._classify_own_notification_records` can tell THIS case apart from a
# cross-child collision or a missing/malformed timestamp without
# re-deriving it.
_POST_START_UNCERTAIN_REASON = (
    "this identity's earliest recorded notification is at or after "
    "the current execution's own start; terminal outcome uncertain, "
    "never settled from this evidence alone"
)


def _classify_notification_group(
    group: _NotificationGroup,
    *,
    child_id: str,
    current: CurrentExecution,
    records_by_child: dict[str, tuple[NotificationRecord, ...]],
) -> tuple[Literal["current", "historical", "unknown"], str | None]:
    """Attribute ONE notification IDENTITY (every occurrence already
    grouped together, real-id groups only -- see
    :func:`_group_child_notifications`) to ``current`` or not
    (INFRA-363 corrective review). Returns ``(kind, reason)`` --
    ``reason`` is only ever set for ``"unknown"``.

    1. FAIL-SAFE, checked FIRST, and able to OVERRIDE rule 2 below: a
       tool-use-id another child's own notification ALSO names is
       genuinely ambiguous evidence, regardless of binding -- returns
       ``"unknown"`` even when this group's id also happens to equal
       ``current``'s own bound id, since a real DB invariant violation
       or malformed evidence could otherwise let a cross-child
       collision masquerade as a clean exact match.
    2. EXACT identity match: ``current`` is bound and this group's
       tool-use-id equals it, and rule 1 did not already override --
       ``"current"``, whatever its timing (the runtime itself proved
       this IS the current execution's own invocation).
    3. Every other case -- a bound current with a DIFFERENT id, an
       unbound current, or an identity-less group (always a singleton
       here) -- is judged purely by timing, using the group's EARLIEST
       ``recorded_at`` as the identity's own epoch (never a single
       echo): strictly BEFORE ``current.started_at`` is the ONLY proof
       of historical provenance (falls through to transcript
       liveness); at or after ``started_at`` is ``"current-uncertain"``
       -- reported ``"unknown"`` here, since a delayed or re-echoed
       PRIOR completion can cross a resume boundary and an unbound
       execution can never be safely closed from timing alone (never
       settled, never counted live); any record in the group with a
       missing or non-epoch-aware ``recorded_at``, or a ``current
       .started_at`` that is missing or naive, makes the WHOLE group
       unattributable -- ``"unknown"``, never guessed either way. This
       is also the CONSERVATIVE outcome for a malformed/timestamp-less
       notification even when the child's own transcript mtime is
       fresh: an unprovable notification MAY be this execution's own
       completion, so it is never overridden by liveness evidence.
    """

    if group.tool_use_id is not None:
        for other_child, other_records in records_by_child.items():
            if other_child == child_id:
                continue
            if any(
                other.tool_use_id == group.tool_use_id for other in other_records
            ):
                return "unknown", (
                    f"tool-use-id {group.tool_use_id} claimed by more than "
                    "one child's notification in this transcript"
                )
        if (
            current.tool_use_id is not None
            and group.tool_use_id == current.tool_use_id
        ):
            return "current", None

    started_at = current.started_at
    if started_at is None or started_at.tzinfo is None:
        return "unknown", (
            "current execution's own started_at is unavailable, so no "
            "notification for this child can be attributed"
        )
    if any(
        record.recorded_at is None or record.recorded_at.tzinfo is None
        for record in group.records
    ):
        return "unknown", (
            "one or more notifications sharing this identity carry no "
            "usable recorded time"
        )
    earliest = min(record.recorded_at for record in group.records)
    if earliest < started_at:
        return "historical", None
    return "unknown", _POST_START_UNCERTAIN_REASON


@dataclass(frozen=True, slots=True)
class ChildObservation:
    """One point-in-time read of the evidence for a single child id.

    ``unknown_kind`` (INFRA-363, Merger correction bef911b4) is set
    ONLY when ``status == "unknown"`` -- see :data:`UnknownKind` for
    what each value means and why a caller settling stale rows must
    never conflate them; it is ``None`` for every other status.
    """

    child_id: str
    status: Status
    evidence: str
    tool_use_id: str | None
    last_activity: datetime | None
    unknown_kind: UnknownKind | None = None
    # INFRA-589: ``True`` ONLY for an ``"unattributable"`` observation
    # of an UNBOUND current execution (``CurrentExecution.tool_use_id
    # is None``) whose every unattributable notification identity is
    # well-formed, claimed by no other child, and merely recorded at or
    # after the execution's own start -- "terminal outcome uncertain".
    # Never set for a cross-child collision, a missing/malformed
    # timestamp, a bound (mismatched-id) execution, an unreadable
    # transcript or an unresolved nested claim. It does NOT make the
    # observation settleable by itself: the caller must still prove
    # this child's own transcript postdates the start and has been
    # quiet long enough (see ``LeadChildTracker
    # .reconcile_stale_children``).
    post_start_uncertain: bool = False


NestedClaimStatus = Literal["claimed", "ambiguous", "unknown"]


@dataclass(frozen=True, slots=True)
class NestedClaim:
    """One child id's resolved NESTED-PARENT evidence (INFRA-378).

    A child forked by a SUBAGENT rather than the root lead session --
    ``spawnDepth`` > 1 in its own ``agent-<child_id>.meta.json``, which
    also names the forking agent's own id as ``parentAgentId`` -- is
    opened by ``LeadChildTracker.child_started`` with ``tool_use_id``
    left ``NULL``: its launch record (the Agent ``tool_result``) and
    its terminal ``<task-notification>`` are never written to the root
    session's own transcript, or to anything else this session's flat
    ``subagents_dir`` otherwise carries for it -- both live exclusively
    in the NESTED PARENT's own transcript
    (``<subagents_dir>/agent-<parentAgentId>.jsonl``), which nothing
    reading only the root transcript and the flat per-child files ever
    scans.

    ``status`` is ``"claimed"`` when EXACTLY ONE nested-parent
    transcript evidences a launch of this child id, THAT claiming
    parent IS the child's own declared ``parentAgentId``, and its
    ``tool_use_id`` equals the child's OWN meta ``toolUseId`` exactly
    -- ``parent_agent_id`` and ``tool_use_id`` are then both set, and
    that parent's transcript is the one whose ``<task-notification>``
    for this child is trusted. ``"ambiguous"`` is more than one
    DISTINCT parent transcript evidencing a launch of the SAME child
    id -- conservative evidence this module never guesses between;
    ``conflicting_tool_use_ids`` then carries every candidate id any of
    those parents evidenced, for journaling. ``"unknown"`` is every
    other case this module cannot resolve without guessing -- the
    declared parent's transcript is missing or unreadable, it exists
    but its launch evidence for this child (if any) never names the
    child's own meta ``toolUseId``, OR exactly one OTHER (non-declared)
    parent's transcript claims this child's toolUseId (a parent
    mismatch: a foreign parent's evidence is never adopted, however
    exact its toolUseId match) -- with ``reason`` set to say which.
    A child with no ``parentAgentId`` at all is not represented by this
    type; :meth:`ChildEvidence._resolve_nested_claim` returns ``None``
    for it instead -- the "unchanged behaviour" hold every ordinary
    (non-nested) child gets.
    """

    child_id: str
    status: NestedClaimStatus
    parent_agent_id: str | None = None
    tool_use_id: str | None = None
    reason: str | None = None
    conflicting_tool_use_ids: frozenset[str] = frozenset()
    #: INFRA-378 correction 898f9f48 (P1): every DISTINCT parent
    #: transcript that claims this child id when ``status ==
    #: "ambiguous"`` -- never collapsed to a single guess. Empty for
    #: every other status.
    conflicting_parent_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class NestedEvidence:
    """The batch result of resolving every nested claim among a set of
    child ids (INFRA-378) -- the shape
    :meth:`~hermes_orchestrator.lead_children.LeadChildTracker
    .reconcile_stale_children` binds before its own per-row settlement
    pass runs, through the SAME :meth:`~hermes_orchestrator
    .lead_children.LeadChildTracker.bind_invocations` an ordinary
    root-transcript producer would use.

    ``launch_bindings`` / ``notification_bindings`` are
    ``child_id -> {tool_use_id}`` maps in the EXACT shape
    :func:`scan_launch_results` / :func:`scan_notification_invocations`
    already produce for root-transcript evidence -- a caller passes
    either straight into ``bind_invocations`` with ``source=
    "launch_result"`` / ``"notification"`` respectively, unchanged.
    ``ambiguous`` is ``child_id -> {tool_use_id, ...}`` for every child
    whose nested claim was ambiguous, for journaling through the
    existing ``lead_child.invocation_ambiguous`` event -- these
    children appear in NEITHER binding map. ``ambiguous_parent_ids`` /
    ``ambiguous_reasons`` (correction 898f9f48, P2) carry the SAME
    children's conflicting parent ids and resolver reason, so the
    caller's ambiguity journal can record the ``nested_fence`` payload
    extras the settlement-time guard checks.
    """

    launch_bindings: dict[str, frozenset[str]]
    notification_bindings: dict[str, frozenset[str]]
    ambiguous: dict[str, frozenset[str]]
    ambiguous_parent_ids: dict[str, frozenset[str]] = field(default_factory=dict)
    ambiguous_reasons: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ChildEvidence:
    """The two artefact locations evidence is read from, if any.

    ``_cache`` (INFRA-378 P5) is ``None`` for every ordinary instance
    (the constructor, :meth:`from_transcript`) -- every read stays
    LIVE, exactly as before: no caching, always the current disk
    contents. Only :meth:`snapshot` returns an instance with a real
    cache dict populated: every read this evidence performs from then
    on is memoized by path for its lifetime, so repeated
    ``observe``/``nested_evidence`` calls against the RETURNED object
    never re-read a file already read once. It is never mutated after
    construction except by growing this cache, so two callers sharing
    one snapshot never see each other's writes race -- there are none.
    """

    transcript_path: Path | None
    subagents_dir: Path | None
    _cache: dict[tuple[str, str], object] | None = field(
        default=None, repr=False, compare=False
    )

    @classmethod
    def from_transcript(cls, transcript_path: Path) -> ChildEvidence:
        """Derive the subagents directory Claude Code keeps alongside
        a lead transcript at ``<session_id>.jsonl``: the same path
        with its suffix dropped, plus ``subagents``."""

        subagents_dir = transcript_path.with_suffix("") / "subagents"
        return cls(
            transcript_path=transcript_path, subagents_dir=subagents_dir
        )

    def _read_text_for(self, path: Path) -> str:
        """Route a text read through this evidence's own cache when it
        has one (INFRA-378 P5), else read live -- see the class
        docstring. Raises exactly like :func:`_read_text`."""

        if self._cache is None:
            return _read_text(path)
        key = ("text", str(path))
        cached = self._cache.get(key, _UNSET)
        if cached is not _UNSET:
            if isinstance(cached, OSError):
                raise cached
            assert isinstance(cached, str)
            return cached
        try:
            text = _read_text(path)
        except OSError as error:
            self._cache[key] = error
            raise
        self._cache[key] = text
        return text

    def _list_directory_for(self, path: Path) -> tuple[str, ...]:
        """Directory-listing counterpart to :meth:`_read_text_for`."""

        if self._cache is None:
            return _list_directory(path)
        key = ("dir", str(path))
        cached = self._cache.get(key, _UNSET)
        if cached is not _UNSET:
            if isinstance(cached, OSError):
                raise cached
            assert isinstance(cached, tuple)
            return cached
        try:
            names = _list_directory(path)
        except OSError as error:
            self._cache[key] = error
            raise
        self._cache[key] = names
        return names

    def _stat_for(self, path: Path) -> os.stat_result | None:
        """Cached ``os.stat`` (INFRA-378 correction 0c0b1589, P2):
        ``None`` when the target is missing or otherwise unstat-able.
        With a populated snapshot cache, a given path is stat'ed AT
        MOST ONCE for the whole pass -- evidence removed or replaced
        on disk after that first stat can never leak a mixed view into
        the same pass's later decisions (:meth:`ChildObservation
        `-classifying callers only ever see this cached result).
        Legacy (uncached) instances always stat live, exactly as
        before."""

        if self._cache is None:
            try:
                return os.stat(path)
            except OSError:
                return None
        key = ("stat", str(path))
        cached = self._cache.get(key, _UNSET)
        if cached is not _UNSET:
            return cached  # type: ignore[return-value]
        try:
            result: os.stat_result | None = os.stat(path)
        except OSError:
            result = None
        self._cache[key] = result
        return result

    def _exists_for(self, path: Path) -> bool:
        """Cached existence check (follows symlinks), built on
        :meth:`_stat_for` -- never a separate, uncached ``Path.exists``
        call."""

        return self._stat_for(path) is not None

    def _lexists_for(self, path: Path) -> bool:
        """Cached ``os.path.lexists`` -- a directory entry exists even
        as a broken symlink, distinct from :meth:`_exists_for`, which
        follows symlinks and requires the TARGET to exist too."""

        if self._cache is None:
            return os.path.lexists(path)
        key = ("lexists", str(path))
        cached = self._cache.get(key, _UNSET)
        if cached is not _UNSET:
            return cached  # type: ignore[return-value]
        result = os.path.lexists(path)
        self._cache[key] = result
        return result

    def _realpath_for(self, path: Path) -> Path | None:
        """Cached ``Path.resolve(strict=True)`` (INFRA-378 P2): ``None``
        for a missing path or a broken symlink. Legacy instances
        resolve live every call, exactly as before."""

        if self._cache is None:
            try:
                return path.resolve(strict=True)
            except OSError:
                return None
        key = ("realpath", str(path))
        cached = self._cache.get(key, _UNSET)
        if cached is not _UNSET:
            return cached  # type: ignore[return-value]
        try:
            result: Path | None = path.resolve(strict=True)
        except OSError:
            result = None
        self._cache[key] = result
        return result

    def _notifications_for(
        self, path: Path
    ) -> dict[str, tuple[str, str | None]]:
        """Cached, PARSED :func:`scan_notifications` result -- computed
        at most once per transcript per pass (INFRA-378 P2), never once
        per child consulting it. INFRA-612: taken from the one streamed
        root index (:meth:`_root_index_for`)."""

        return self._root_index_for(path).last_status

    def _root_index_for(self, path: Path) -> _RootTranscriptIndex:
        """The ROOT transcript's parsed evidence from ONE streamed pass
        (INFRA-612), memoized per path on a snapshot. Only the parsed
        index is ever cached -- never the transcript's text -- so a
        snapshot of a 120 MB lead transcript costs what its
        notifications cost, not what the file costs."""

        if self._cache is None:
            return _root_index_from_path(path, _default_lines)
        key = ("root_index", str(path))
        cached = self._cache.get(key, _UNSET)
        if cached is not _UNSET:
            return cached  # type: ignore[return-value]
        result = _root_index_from_path(path, _default_lines)
        self._cache[key] = result
        return result

    def _notification_records_for(
        self, path: Path | None, *, envelope: Envelope = "transcript"
    ) -> dict[str, tuple[NotificationRecord, ...]] | None:
        """Cached, PARSED :func:`scan_notification_records` result,
        keyed by ``(path, envelope)`` (INFRA-378 P2) -- the ROOT
        transcript (``envelope="transcript"``, the default) every
        row's ``observe`` call reads is parsed exactly once per pass,
        never once per row. A nested PARENT transcript's native
        notifications no longer route through here (Packet 3): see
        :meth:`_parent_index_for`, which derives them from the SAME
        single traversal as that parent's launch-result index. ``None``
        path is a convenience no-op (``{}``), matching every caller's
        own "no parent transcript" handling."""

        if path is None:
            return {}
        if envelope == "transcript":
            return self._root_index_for(path).records
        if self._cache is None:
            return scan_notification_records(path, envelope=envelope)
        key = ("notif_records", str(path), envelope)
        cached = self._cache.get(key, _UNSET)
        if cached is not _UNSET:
            return cached  # type: ignore[return-value]
        result = scan_notification_records(path, envelope=envelope)
        self._cache[key] = result
        return result

    def _parent_index_for(self, path: Path) -> _ParentTranscriptIndex:
        """Cached, PARSED :func:`_index_parent_transcript` result
        (INFRA-378 Packet 3, superseding correction 0c0b1589's separate
        ``_launch_results_for`` and the native
        ``_notification_records_for`` calls it replaces): ONE nested
        parent transcript's own text is traversed exactly ONCE per
        pass -- never once for its launch evidence and again,
        independently, for its native notification evidence -- however
        many children's claims resolve against it (the exact
        ``children x parents`` perf defect correction 0c0b1589 closed
        for launches alone; this closes it for BOTH indexes together,
        from one shared traversal).

        A missing, or existing-but-unreadable, parent transcript
        carries no launch or notification evidence at all -- exactly
        :func:`scan_launch_results` and
        :func:`scan_notification_records`'s own OSError tolerance --
        and is marked ``readable=False`` (INFRA-612: streamed, never
        read whole or cached as text)."""

        if self._cache is None:
            return _parent_index_from_path(path, _default_lines)
        key = ("parent_index", str(path))
        cached = self._cache.get(key, _UNSET)
        if cached is not _UNSET:
            return cached  # type: ignore[return-value]
        result = _parent_index_from_path(path, _default_lines)
        self._cache[key] = result
        return result

    def snapshot(self, child_ids: Iterable[str]) -> ChildEvidence:
        """Collect ONE bounded, immutable PARSED inventory for
        ``child_ids`` outside any transaction, then return an evidence
        view backed by it (INFRA-378 correction 0c0b1589, P2, building
        on P5): every subsequent ``observe``/``nested_evidence``/
        ``_resolve_nested_claim`` call against the RETURNED object
        consults ONLY this inventory -- no path is ever opened,
        stat'ed, or read again, and no transcript already captured here
        is ever re-parsed -- so evidence changed or removed on disk
        after this call returns can never reach this same pass's
        decisions; the pass settles from one coherent, pre-mutation
        view even when a competing writer mutates the filesystem while
        this pass is still running. A caller needing a FRESH read (the
        next reconciliation pass, or any other independent batch)
        takes a new snapshot instead; a populated snapshot deliberately
        never re-reads.

        Captured, each exactly once: the root transcript's PARSED
        notification index (if configured -- INFRA-612: streamed in one
        pass, the text itself is never held); every requested child's
        own ``meta.json``
        existence AND text, and its own ``agent-<id>.jsonl`` transcript
        STAT (liveness never needs its content, only its mtime) --
        this closes the exact gap where ``observe`` used to perform
        its own uncached ``exists``/``stat`` calls after collection;
        and -- ONLY when at least one requested child's metadata
        validates as a genuine nested declaration (INFRA-378 P3) --
        every canonical ``agent-*.jsonl`` transcript directly under
        ``subagents_dir`` (the complete, bounded parent inventory P1
        requires), each streamed exactly once into its parsed
        :class:`_ParentTranscriptIndex` regardless of how many
        children's claims it resolves. A child whose metadata is
        missing, unreadable, or not a nested declaration at all costs
        only its own one meta read and one transcript stat.

        INFRA-612: transcripts are frozen as their PARSED indexes, never
        as text -- a 120 MB lead transcript and a thousand subagent
        transcripts cost only the evidence lines they carry. A
        mutation after this call returns can change what a FRESH
        snapshot would see, never what THIS one computes.
        """

        snap = ChildEvidence(
            transcript_path=self.transcript_path,
            subagents_dir=self.subagents_dir,
            _cache={},
        )
        if snap.transcript_path is not None:
            # INFRA-612: freeze the root transcript's PARSED index (one
            # streamed pass), never its text.
            snap._root_index_for(snap.transcript_path)
        any_nested = False
        for child_id in child_ids:
            if not child_id:
                continue
            if snap.subagents_dir is not None:
                snap._exists_for(
                    snap.subagents_dir / f"agent-{child_id}.meta.json"
                )
                snap._stat_for(
                    snap.subagents_dir / f"agent-{child_id}.jsonl"
                )
            declared = snap._nested_declared_parent(child_id)
            if isinstance(declared, str):
                any_nested = True
        if any_nested and snap.subagents_dir is not None:
            for parent_id in snap._plausible_parent_ids():
                parent_path = snap._validated_agent_path(parent_id)
                if parent_path is None:
                    continue
                snap._parent_index_for(parent_path)
                snap._lexists_for(parent_path)
        return snap

    def observe(
        self,
        child_id: str,
        *,
        now: datetime,
        stale_after: timedelta,
        current: CurrentExecution | None = None,
    ) -> ChildObservation:
        """Classify ``child_id`` against whatever artefacts exist.

        Order of evidence, most authoritative first:

        1. A completion notification in the parent transcript whose
           ``<task-id>`` equals ``child_id`` settles it outright as
           ``"completed"`` or ``"failed"``.
        2. Otherwise, the child's own subagent transcript
           (``agent-<child_id>.jsonl``): a recent mtime (within
           ``stale_after`` of ``now``) is ``"live"``; an older one is
           ``"inactive"``. Its sibling ``.meta.json`` carries no
           status of its own, but its ``toolUseId`` is read and
           carried on the observation either way.
        3. With neither the parent transcript nor a subagent
           transcript for this child, the evidence is ``"unknown"`` --
           this child cannot be classified as live or dead at all, and
           the caller (:mod:`lead_children`) is the one that decides
           what an ``"unknown"`` child this old implies.

        With ``current=None`` (every legacy caller), step 1 is exactly
        as above: the LAST notification this transcript ever carried
        for ``child_id`` (:func:`scan_notifications`) wins outright,
        whatever its age.

        INFRA-363 (regression follow-up to INFRA-359, live proof
        ``resumed-accounting-live-evidence.json``; corrective review
        following an independently reproduced counterexample from Root
        /PR2 Helper): a resumed child posts a SECOND, later execution
        whose own notification has not arrived yet, but the transcript
        still carries the FIRST execution's completion notification
        for the same ``task-id`` -- possibly TWICE (a ``queue
        -operation`` record and its echoed ``user`` record).
        ``scan_notifications``' last-status-wins view cannot tell the
        two executions apart by status alone.

        With ``current`` given, step 1 instead groups EVERY
        notification this transcript carries for ``child_id`` by
        invocation IDENTITY (:func:`_group_child_notifications` over
        :func:`scan_notification_records`, nothing collapsed) and
        attributes each GROUP -- never a single echo in isolation, or
        a later echo recorded after ``current`` started can look
        ambiguous even though the identity's true, earlier occurrence
        plainly predates it. Grouping applies ONLY to records sharing a
        REAL ``tool_use_id`` -- a true invocation identity whose echoes
        are provably the SAME occurrence; an identity-less record
        (``tool_use_id is None``) is always its OWN singleton group and
        is classified purely on its OWN ``recorded_at`` -- content
        equality (even an identical status and body) is never treated
        as proof two identity-less notifications are the same
        occurrence, so an ancient identity-less completion can never
        launder a genuinely later, independent identity-less one into
        "historical" alongside it:

        * a tool-use-id another child's own notification also claims
          is a FAIL-SAFE checked first, able to override even an exact
          match below (a real invariant violation or malformed
          evidence must never masquerade as clean) -- ``"unknown"``;
        * otherwise, an EXACT match -- the group's tool-use-id equals
          ``current.tool_use_id`` -- is ``current``'s own terminal
          outcome (``"completed"``/``"failed"``), whatever its timing;
        * otherwise (a different bound id, an unbound ``current``, or
          an identity-less group) the group's EARLIEST ``recorded_at``
          across every occurrence decides: strictly BEFORE ``current
          .started_at`` proves historical -- ignored entirely, exactly
          as if no notification existed, falling through to step 2;
          at or after ``started_at`` is current-UNCERTAIN -- a delayed
          or re-echoed notification can cross a resume boundary, and
          an unbound execution can never be safely closed from timing
          alone, so this is reported ``"unknown"`` (never settled,
          never counted live);
        * a missing/non-epoch-aware timestamp anywhere in the
          identity's own occurrences, or on ``current.started_at``
          itself, is likewise ``"unknown"`` -- never guessed either
          way, and this holds EVEN WHEN the child's own subagent
          transcript mtime is fresh: an unprovable notification MAY be
          this execution's own completion, so liveness evidence never
          overrides it (the required conservative posture, not a
          defect).

        ALL of a child's groups are classified before step 1 ever
        returns (Merger correction 0fdf2dad): an ``"unknown"``
        /conflicting group -- a coexisting, DIFFERENT identity this
        transcript also names for the SAME child, whose own timing
        cannot prove it historical -- takes precedence over an
        apparently exact match found among the OTHER groups, even when
        that other group's id equals ``current.tool_use_id``. Two
        records naming the SAME identity (echoes of one occurrence)
        were already merged into ONE group above, so this never blocks
        a genuine repeat of the current execution's own notification --
        only a genuinely coexisting, DIFFERENT identity does. A
        ``"historical"`` group never blocks (it is exactly as if it did
        not exist). ``scan_notification_records`` returning ``None``
        (the transcript EXISTS but could not be READ -- a permission
        error, a directory in place of the file, any other ``OSError``
        once existence is not in question) is likewise
        ``"unknown"``/``"unattributable"`` before step 1 even begins --
        present-but-unreadable evidence is never treated as the
        genuinely empty scan a missing transcript produces.

        Step 2 (transcript liveness) is ALSO current-execution-aware
        when ``current`` is given: a subagent transcript's mtime only
        counts as ``"live"`` when it postdates ``current.started_at``
        (in addition to being within ``stale_after`` of ``now``). A
        mtime that does NOT postdate ``started_at`` is a leftover
        artefact from a PRIOR execution of the same child -- proof of
        history, never of this execution's liveness OR its death, so
        it is reported ``"unknown"`` (``unknown_kind="historical_artefact"``,
        Merger correction bef911b4 P2) rather than ``"inactive"``: only
        an artefact created AFTER ``current.started_at`` that later
        exceeds ``stale_after`` may ever settle as ``"inactive"``.

        Every ``"unknown"`` observation carries a typed
        :attr:`~ChildObservation.unknown_kind` (Merger correction
        bef911b4 P1) so a caller settling stale rows (:meth:`~hermes
        _orchestrator.lead_children.LeadChildTracker
        .reconcile_stale_children`) can tell genuinely ABSENT evidence
        (``"no_artefacts"`` -- the only kind an age-based cleanup may
        ever act on) apart from PRESENT evidence that simply cannot
        (yet) be attributed (``"unattributable"`` or
        ``"historical_artefact"``) -- ageing an unattributable row
        never manufactures the identity proof it is missing.
        ``"no_artefacts"`` is reserved EXACTLY for a child this
        transcript's own notifications and this subagents directory
        have NEVER mentioned at all (operator advisory following
        bef911b4): a notification for this child that every group
        proved historical (ignored, per above) and/or an
        ``agent-<id>.meta.json`` with no sibling transcript file are
        both PRESENT evidence -- ``"unattributable"`` -- even though
        neither resolves this execution's own status on its own.
        """

        notification_evidence_present = False
        if self.transcript_path is not None:
            if current is None:
                found = self._notifications_for(self.transcript_path).get(
                    child_id
                )
                if found is not None:
                    status, tool_use_id = found
                    return ChildObservation(
                        child_id=child_id,
                        status=status,
                        evidence=f"task-notification:{status}",
                        tool_use_id=tool_use_id,
                        last_activity=None,
                    )
            else:
                records_by_child = self._notification_records_for(
                    self.transcript_path
                )
                if records_by_child is None:
                    # Merger correction 0fdf2dad: the transcript EXISTS
                    # but could not be read -- present-but-unreadable
                    # evidence, never indistinguishable from a
                    # genuinely absent transcript. Never settled, never
                    # counted live, never eligible for age-based
                    # ``"no_artefacts"`` cleanup.
                    return ChildObservation(
                        child_id=child_id,
                        status="unknown",
                        evidence=(
                            "transcript scan unavailable: the parent "
                            "transcript exists but could not be read"
                        ),
                        tool_use_id=None,
                        last_activity=None,
                        unknown_kind="unattributable",
                    )
                own_records = records_by_child.get(child_id, ())
                if own_records:
                    # Operator advisory (bef911b4 follow-up): ANY
                    # notification record for this child -- even one
                    # every group below proves HISTORICAL and ignores
                    # -- is PRESENT evidence a restart/legacy session
                    # with genuinely NO artefacts cannot have. It must
                    # disqualify the final "no_artefacts" fallback
                    # below even when nothing here resolves to
                    # ``"current"`` or ``"unknown"`` on its own.
                    notification_evidence_present = True
                    result = self._classify_own_notification_records(
                        child_id, current=current, records_by_child=records_by_child
                    )
                    if result is not None and result.post_start_uncertain:
                        # INFRA-589: a declared-but-unresolved nested
                        # claim (step below) is a fence of its own --
                        # never let the post-start marker bypass it.
                        nested_claim = self._resolve_nested_claim(child_id)
                        if nested_claim is not None and (
                            nested_claim.status != "claimed"
                        ):
                            result = dataclasses.replace(
                                result, post_start_uncertain=False
                            )
                    if result is not None:
                        return result
                    # Every identity for this child is proven HISTORICAL
                    # (an older bound invocation, or an earliest recorded
                    # time before current's own started_at) -- ignored
                    # entirely, exactly as if no notification existed;
                    # falls through to nested-parent evidence, then to
                    # transcript liveness below.

        if current is not None:
            # INFRA-378: a child forked by a SUBAGENT (``spawnDepth`` >
            # 1 in its own ``agent-<child_id>.meta.json``) never posts
            # its launch record or its terminal notification to THIS
            # transcript, or to any file this session's own
            # ``subagents_dir`` otherwise carries for it -- both live
            # exclusively in the NESTED PARENT's own transcript (real
            # evidence, verified on disk: everything else about the
            # child, including its ``meta.json``, sits FLAT in this
            # SAME ``subagents_dir``, but the notification and launch
            # record never do). A child with no ``parentAgentId`` at
            # all is completely unaffected: :meth:`_resolve_nested_claim`
            # returns ``None`` and this is a no-op -- the "no
            # parentAgentId -> unchanged behaviour" hold.
            #
            # Correction 898f9f48 (P2): an AMBIGUOUS or UNKNOWN nested
            # claim is NEVER a no-op that falls through to this same
            # child's OWN subagent transcript mtime below -- that
            # transcript exists and updates for a nested child exactly
            # like any other, so falling through would let ordinary
            # liveness/staleness aging settle a child whose parent
            # evidence is missing, unreadable, mismatched, or actively
            # contradictory. A declared-but-unresolved nested claim is
            # ALWAYS present-but-unattributable, immediately, whatever
            # its own transcript's mtime says -- this is the fence a
            # settlement caller (:meth:`~hermes_orchestrator
            # .lead_children.LeadChildTracker.reconcile_stale_children`)
            # relies on never to settle a still-contested child from
            # stale-transcript evidence alone.
            nested_claim = self._resolve_nested_claim(child_id)
            if nested_claim is not None and nested_claim.status != "claimed":
                return ChildObservation(
                    child_id=child_id,
                    status="unknown",
                    evidence=(
                        f"nested parent claim {nested_claim.status}: "
                        f"{nested_claim.reason or 'no further detail'}"
                    ),
                    tool_use_id=None,
                    last_activity=None,
                    unknown_kind="unattributable",
                )
            if nested_claim is not None and nested_claim.status == "claimed":
                assert nested_claim.parent_agent_id is not None
                assert self.subagents_dir is not None
                parent_path = self._validated_agent_path(
                    nested_claim.parent_agent_id
                )
                nested_records_by_child = (
                    self._parent_index_for(parent_path).notification_records
                    if parent_path is not None
                    else {}
                )
                if nested_records_by_child:
                    if nested_records_by_child.get(child_id):
                        notification_evidence_present = True
                    result = self._classify_own_notification_records(
                        child_id,
                        current=current,
                        records_by_child=nested_records_by_child,
                    )
                    if result is not None:
                        return result

        tool_use_id: str | None = None
        meta_evidence_present = False
        if self.subagents_dir is not None:
            meta_path = self.subagents_dir / f"agent-{child_id}.meta.json"
            # INFRA-378 correction 0c0b1589 (P2): a CACHED existence
            # check, never a fresh ``Path.exists()`` call -- with a
            # populated snapshot, this consults exactly the same
            # pre-collection view every other read against this
            # snapshot does, so evidence removed after collection can
            # never flip this outcome mid-pass.
            if self._exists_for(meta_path):
                # Operator advisory (bef911b4 follow-up): a meta.json
                # with no sibling transcript file is PRESENT evidence
                # (the agent was spawned) even though it carries no
                # timestamp of its own to attribute against
                # ``started_at`` -- never "no_artefacts" either.
                meta_evidence_present = True
                try:
                    meta = json.loads(self._read_text_for(meta_path))
                except (OSError, ValueError):
                    meta = None
                if isinstance(meta, dict):
                    raw_tool_use_id = meta.get("toolUseId")
                    if isinstance(raw_tool_use_id, str):
                        tool_use_id = raw_tool_use_id

            transcript_file = self.subagents_dir / f"agent-{child_id}.jsonl"
            # INFRA-378 correction 0c0b1589 (P2): ONE cached stat
            # replaces the prior uncached ``exists()`` + ``stat()``
            # pair -- both the presence check and the mtime below now
            # come from the SAME single, memoized syscall.
            file_stat = self._stat_for(transcript_file)
            if file_stat is not None:
                mtime = datetime.fromtimestamp(
                    file_stat.st_mtime, tz=UTC
                )
                # INFRA-363 (corrective review point 4; Merger
                # correction bef911b4 P2): a recent mtime alone is not
                # proof of CURRENT liveness -- it may be a leftover
                # artefact from an EARLIER execution of this same
                # child. When ``current`` is given, the mtime must
                # also postdate this execution's own ``started_at``;
                # without that proof (or without ``current`` at all,
                # the legacy posture) age alone still governs.
                postdates_start = True
                if current is not None:
                    started_at = current.started_at
                    postdates_start = (
                        started_at is not None
                        and started_at.tzinfo is not None
                        and mtime > started_at
                    )
                age = now - mtime
                age_text = format_age(age)
                if not postdates_start:
                    # P2: an mtime that does NOT postdate ``started_at``
                    # is HISTORICAL evidence -- proof of an EARLIER
                    # execution, never this one's liveness or its
                    # death. It is never ``"inactive"`` (which a caller
                    # settles immediately, unconditionally) and never
                    # routed to legacy age-based cleanup either (it is
                    # present evidence, not an absence of it) -- only a
                    # FRESH artefact, created after this execution
                    # started, can ever support an inactive settlement.
                    return ChildObservation(
                        child_id=child_id,
                        status="unknown",
                        evidence=(
                            "transcript mtime does not postdate current "
                            f"execution start (age {age_text})"
                        ),
                        tool_use_id=tool_use_id,
                        last_activity=mtime,
                        unknown_kind="historical_artefact",
                    )
                if age <= stale_after:
                    return ChildObservation(
                        child_id=child_id,
                        status="live",
                        evidence=f"transcript active {age_text}",
                        tool_use_id=tool_use_id,
                        last_activity=mtime,
                    )
                return ChildObservation(
                    child_id=child_id,
                    status="inactive",
                    evidence=f"no activity for {age_text}",
                    tool_use_id=tool_use_id,
                    last_activity=mtime,
                )

        if notification_evidence_present or meta_evidence_present:
            # Operator advisory (bef911b4 follow-up): SOME evidence
            # exists for this child -- a notification (even one every
            # group proved historical), and/or spawn metadata with no
            # transcript -- but none of it can be attributed to the
            # current execution. This is never "no_artefacts": that
            # kind is reserved for a child this transcript and this
            # subagents directory have NEVER mentioned at all, the
            # only case an age-based cleanup may ever act on.
            present = []
            if notification_evidence_present:
                present.append("a notification")
            if meta_evidence_present:
                present.append("spawn metadata with no transcript")
            return ChildObservation(
                child_id=child_id,
                status="unknown",
                evidence=(
                    f"{' and '.join(present)} exist for this child but "
                    "cannot be attributed to the current execution"
                ),
                tool_use_id=tool_use_id,
                last_activity=None,
                unknown_kind="unattributable",
            )

        return ChildObservation(
            child_id=child_id,
            status="unknown",
            evidence="no managed-child artefacts",
            tool_use_id=tool_use_id,
            last_activity=None,
            unknown_kind="no_artefacts",
        )

    def _classify_own_notification_records(
        self,
        child_id: str,
        *,
        current: CurrentExecution,
        records_by_child: dict[str, tuple[NotificationRecord, ...]],
    ) -> ChildObservation | None:
        """Attribute ``child_id``'s own records within ONE transcript's
        ``records_by_child`` map -- the exact grouping/classification
        pipeline :meth:`observe` step 1 always ran inline against its
        OWN ``transcript_path`` (INFRA-378 extracted this, unchanged,
        so the identical rule also applies to a NESTED parent's own
        transcript; see :meth:`_resolve_nested_claim`), whose
        ``records_by_child`` is scoped to that parent's own transcript
        rather than the root session's -- exactly the right scope for
        the cross-child fail-safe below, since a nested parent's own
        siblings are the children whose notifications could collide.

        Returns a terminal :class:`ChildObservation` for a settleable
        completion/failure or an unattributable conflict, or ``None``
        when ``child_id`` carries no records at all in this map, or
        every identity for it is proven HISTORICAL -- signalling the
        caller to fall through exactly as if this map carried no
        evidence for the child at all.
        """

        own_records = records_by_child.get(child_id, ())
        if not own_records:
            return None
        groups = _group_child_notifications(own_records)
        classified = [
            (
                *_classify_notification_group(
                    group,
                    child_id=child_id,
                    current=current,
                    records_by_child=records_by_child,
                ),
                group,
            )
            for group in groups
        ]
        # Merger correction 0fdf2dad (evaluate EVERY same-child group
        # before returning a terminal result): an "unknown"/conflicting
        # group -- a different, coexisting identity this transcript
        # also names for the SAME child, whose own timing cannot prove
        # it historical -- takes precedence over an apparently
        # exact-current match found among the OTHER groups. Two
        # records that are provably the SAME occurrence (identical
        # tool-use-id) were already merged into ONE group by
        # :func:`_group_child_notifications`, so this never blocks a
        # genuine repeat/echo of the current execution's own terminal
        # notification -- only a DIFFERENT, coexisting identity does.
        # "historical" groups never block (per the prior round): a
        # group proven older than ``started_at`` is exactly as if it
        # did not exist.
        unknown_entries = [
            (reason, group) for kind, reason, group in classified if kind == "unknown"
        ]
        current_groups = [
            group for kind, _reason, group in classified if kind == "current"
        ]
        if unknown_entries:
            conflicting_ids = sorted(
                {group.tool_use_id or "<no-id>" for _reason, group in unknown_entries}
            )
            reason = unknown_entries[-1][0] or (
                "notification cannot be attributed to the current execution"
            )
            if current_groups:
                matching_id = current_groups[-1].tool_use_id
                evidence = (
                    f"tool-use-id {matching_id} matches the current "
                    "execution's own invocation, but a coexisting "
                    f"notification ({', '.join(conflicting_ids)}) for the "
                    f"same child is unattributable: {reason}"
                )
            else:
                evidence = reason
            return ChildObservation(
                child_id=child_id,
                status="unknown",
                evidence=evidence,
                tool_use_id=None,
                last_activity=None,
                unknown_kind="unattributable",
                post_start_uncertain=(
                    current.tool_use_id is None
                    and not current_groups
                    and all(
                        entry_reason == _POST_START_UNCERTAIN_REASON
                        for entry_reason, _group in unknown_entries
                    )
                ),
            )
        if current_groups:
            group = current_groups[-1]
            return ChildObservation(
                child_id=child_id,
                status=group.status,
                evidence=f"task-notification:{group.status}",
                tool_use_id=group.tool_use_id,
                last_activity=None,
            )
        # Every identity for this child is proven HISTORICAL (an older
        # bound invocation, or an earliest recorded time before
        # current's own started_at) -- ignored entirely, exactly as if
        # no notification existed.
        return None

    def own_transcript_mtime(self, child_id: str) -> datetime | None:
        """This child's OWN ``agent-<child_id>.jsonl`` subagent
        transcript mtime (UTC), read through the same cached stat
        :meth:`observe` uses -- with a snapshot, the one frozen view --
        or ``None`` when there is no subagents directory or no such
        transcript (INFRA-589)."""

        if self.subagents_dir is None:
            return None
        file_stat = self._stat_for(self.subagents_dir / f"agent-{child_id}.jsonl")
        if file_stat is None:
            return None
        return datetime.fromtimestamp(file_stat.st_mtime, tz=UTC)

    def _nested_declared_parent(self, child_id: str) -> str | None | object:
        """Typed parse of ``child_id``'s own
        ``agent-<child_id>.meta.json`` for a nested declaration
        (INFRA-378 Packet 2, tightening correction 0c0b1589's P1 and
        898f9f48's P3). Returns one of three outcomes:

        * ``None`` -- EITHER the meta.json is GENUINELY ABSENT (no
          ``subagents_dir``, or the file itself does not exist), OR the
          document parses cleanly as a JSON object whose
          ``parentAgentId`` key is GENUINELY ABSENT from it -- an
          ORDINARY, unnested child, completely unaffected by anything
          nested-specific. This is the SOLE trigger for every nested
          code path in this module, and the ONLY two ways to reach it:
          a PRESENT-but-unreadable, malformed, or non-object document
          is NEVER folded into this same outcome (Packet 2: the prior
          draft treated ANY read or parse failure -- a permission
          error, truncated JSON, a JSON array instead of an object --
          exactly like a genuinely missing file, silently promoting a
          present-but-unattributable document to "ordinary"; only a
          document that ACTUALLY PARSES as an object can prove its own
          key is absent).
        * a validated, canonical parent agent id (``str``, matching
          ``^[0-9a-f]{17}$`` exactly, taken VERBATIM from the JSON
          value -- never stripped, normalized, or otherwise sanitized)
          -- ready to construct a path from.
        * the module sentinel :data:`_INVALID_NESTED_META` -- EITHER
          the meta.json is PRESENT but could not be read (permission
          denied, a directory left in place of the file, any other
          ``OSError`` once its existence is not in question), OR it
          read but failed to parse as JSON, OR it parsed to something
          other than a JSON object (Packet 2: none of these can prove
          ``parentAgentId``'s absence, so none may select the ordinary
          path) -- OR the key IS PRESENT but its value is invalid:
          blank, non-string, whitespace-padded, containing a path
          separator or a dot segment, absolute, or otherwise failing
          the canonical ``^[0-9a-f]{17}$`` syntax exactly (no
          ``.strip()`` is ever applied before this match, so a
          padded-but-otherwise-valid id is invalid, never silently
          trimmed into a valid one); OR ``spawnDepth`` is not an
          ``int`` strictly greater than 1; OR ``isFork`` is PRESENT and
          not exactly Python ``True`` -- explicit JSON ``null``,
          ``false``, and any non-boolean value are each invalid (only
          an ABSENT ``isFork`` key or a value of exactly ``True`` is
          valid; verified against a live capture: every fork-type
          nested child carries ``isFork: true``, but a genuine
          ``Explore``-type nested child carries no ``isFork`` key at
          all -- requiring it true would hold that genuine child
          forever). NEVER treated as ordinary, and an unvalidated
          ``parentAgentId`` value is NEVER used to construct a path --
          the caller must hold this child unknown/unattributable.
        """

        if self.subagents_dir is None:
            return None
        meta_path = self.subagents_dir / f"agent-{child_id}.meta.json"
        try:
            text = self._read_text_for(meta_path)
        except FileNotFoundError:
            # A dangling symlink is lexically PRESENT but unreadable;
            # only a genuinely absent directory entry is ordinary.
            return _INVALID_NESTED_META if self._lexists_for(meta_path) else None
        except OSError:
            # PRESENT but unreadable (permission denied, a directory
            # left in place of the file, ...) -- can never prove
            # ``parentAgentId``'s absence.
            return _INVALID_NESTED_META
        try:
            meta = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            # PRESENT but malformed JSON -- likewise never proves
            # absence.
            return _INVALID_NESTED_META
        if not isinstance(meta, dict):
            # PRESENT, valid JSON, but not an object -- the producer's
            # metadata document is always an object; this can never
            # prove key absence either.
            return _INVALID_NESTED_META
        if "parentAgentId" not in meta:
            # A successfully parsed OBJECT genuinely lacking the key --
            # the ONLY other ordinary case.
            return None
        raw_parent = meta["parentAgentId"]
        spawn_depth = meta.get("spawnDepth")
        # ``"isFork" not in meta`` -- ABSENT -- is valid; a PRESENT
        # value must be exactly ``True`` (an explicit JSON ``null`` is
        # ``meta["isFork"] is None``, distinct from the key never
        # having existed, and is therefore invalid here, unlike
        # ``meta.get("isFork")``'s collapse of the two).
        is_fork_valid = "isFork" not in meta or meta["isFork"] is True
        valid = (
            isinstance(raw_parent, str)
            and bool(_AGENT_ID_RE.match(raw_parent))
            and isinstance(spawn_depth, int)
            and not isinstance(spawn_depth, bool)
            and spawn_depth > 1
            and is_fork_valid
        )
        return raw_parent if valid else _INVALID_NESTED_META

    def _validated_agent_path(self, agent_id: str) -> Path | None:
        """A ``subagents_dir``-relative ``agent-<agent_id>.jsonl`` path
        (INFRA-378 P3), refused (``None``, never raises) unless
        ``agent_id`` matches the producer's own canonical
        ``^[0-9a-f]{17}$`` syntax AND -- when the file exists -- its
        real path, resolved through any symlink, is still a DIRECT
        CHILD of the exact, real ``subagents_dir`` (a symlink escape is
        refused outright, never read). A simple missing file, or a
        ``subagents_dir`` that cannot itself be resolved, is NOT
        refused here (the unresolved candidate path is returned
        unchanged) -- only a canonical-looking id and a GENUINE escape
        are; the caller's own missing/unreadable handling still applies
        to whatever this returns."""

        if self.subagents_dir is None or not _AGENT_ID_RE.match(agent_id):
            return None
        candidate = self.subagents_dir / f"agent-{agent_id}.jsonl"
        real_dir = self._realpath_for(self.subagents_dir)
        if real_dir is None:
            return candidate
        resolved = self._realpath_for(candidate)
        if resolved is None:
            return candidate
        if resolved.parent != real_dir:
            return None
        return candidate

    def _plausible_parent_ids(self) -> tuple[str, ...]:
        """The COMPLETE, bounded inventory of every canonical
        ``agent-<id>.jsonl`` transcript directly under
        ``subagents_dir`` (INFRA-378 correction 898f9f48, P1) -- every
        agent this session's own flat evidence directory carries a
        transcript for, not only ids some sibling's meta.json happens
        to declare as its parent. A second, genuinely independent
        transcript that launches a child is therefore discoverable even
        when no sibling names it -- closing the exact gap the
        correction's evidence describes. A canonical-looking entry that
        turns out to be a symlink escaping ``subagents_dir`` is
        excluded outright (:meth:`_validated_agent_path`), never
        trusted as a plausible parent.

        Memoized (INFRA-378 correction 0c0b1589, P2): computed at most
        once per snapshot, reused by every child's claim resolution."""

        if self._cache is not None:
            cached = self._cache.get(("plausible_parent_ids",), _UNSET)
            if cached is not _UNSET:
                return cached  # type: ignore[return-value]
        if self.subagents_dir is None:
            ids: tuple[str, ...] = ()
        else:
            try:
                names = self._list_directory_for(self.subagents_dir)
            except OSError:
                names = ()
            found: list[str] = []
            for name in names:
                match = _AGENT_JSONL_RE.match(name)
                if match is None:
                    continue
                agent_id = match.group(1)
                if self._validated_agent_path(agent_id) is not None:
                    found.append(agent_id)
            ids = tuple(sorted(found))
        if self._cache is not None:
            self._cache[("plausible_parent_ids",)] = ids
        return ids

    def _nested_claimants_full(self) -> dict[str, dict[str, frozenset[str]]]:
        """``parent_agent_id -> (child_id -> {tool_use_id, ...})`` from
        EVERY plausible parent's OWN launch-result evidence (INFRA-378
        P1/P5/Packet 3) -- one :meth:`_parent_index_for` call per
        DISTINCT transcript in :meth:`_plausible_parent_ids`'s complete
        inventory, computed ONCE and reused for every child resolved
        against it (never once per child -- the exact perf defect P5
        closes), and -- Packet 3 -- from the SAME single traversal that
        also derives that parent's native notification index, never a
        second, independent full parse of the identical text.

        The WHOLE result is additionally memoized (INFRA-378 correction
        0c0b1589, P2): :meth:`_resolve_nested_claim` used to call this
        once per child, re-running the parent scan every time even
        though the underlying text was already cached -- five children
        sharing one parent caused ten full parses. Now computed at most
        once per snapshot. Callers must never mutate the returned
        mapping (:meth:`_resolve_nested_claim` reads it read-only)."""

        if self._cache is not None:
            cached = self._cache.get(("nested_claimants_full",), _UNSET)
            if cached is not _UNSET:
                return cached  # type: ignore[return-value]
        result: dict[str, dict[str, frozenset[str]]] = {}
        for parent in self._plausible_parent_ids():
            path = self._validated_agent_path(parent)
            if path is None:
                result[parent] = {}
                continue
            result[parent] = self._parent_index_for(path).launch_results
        if self._cache is not None:
            self._cache[("nested_claimants_full",)] = result
        return result

    def _resolve_nested_claim(self, child_id: str) -> NestedClaim | None:
        """Resolve ``child_id``'s nested-parent evidence (INFRA-378),
        or ``None`` when it carries no ``parentAgentId`` at all -- an
        ordinary child, completely unaffected by anything below (the
        "no parentAgentId -> unchanged behaviour" hold).

        Holds, never guessed:

        * the meta.json DECLARES nesting but fails the producer's own
          required invariants (P3: ``spawnDepth`` an int > 1,
          ``parentAgentId`` canonical, ``isFork`` absent-or-``True``)
          -- ``"unknown"``, and the unvalidated value is never used to
          construct a path;
        * the child's own meta ``toolUseId`` is missing/unreadable --
          ``"unknown"``;
        * more than one DISTINCT transcript in the COMPLETE parent
          inventory (P1 -- every canonical ``agent-*.jsonl`` directly
          under ``subagents_dir``, not only ids some sibling declares)
          evidences a launch of this SAME child id -- ``"ambiguous"``,
          never guessed between, whatever tool_use_id(s) each names;
        * exactly one parent transcript claims this child, but names
          MORE than one distinct launch (tool_use_id) for it -- ``
          "ambiguous"`` (P1: exact singleton launch identity required,
          never mere membership of the expected id among several);
        * exactly one parent transcript evidences a launch of this
          child id, but that claiming parent is NOT the child's own
          declared ``parentAgentId`` -- ``"unknown"`` (parent mismatch:
          a foreign parent's evidence, even a toolUseId-exact one, is
          never adopted for a child that declares someone else);
        * exactly one parent transcript evidences a launch of this
          child id, IS the child's own declared parent, but not with
          the child's OWN meta ``toolUseId`` exactly -- ``"unknown"``
          (contradictory launch evidence, never adopted);
        * no parent transcript evidences a launch of this child id at
          all -- resolved against the DECLARED parent specifically:
          its transcript missing, unreadable, or simply silent about
          this child are each reported (``reason`` differs) but all
          resolve ``"unknown"``.

        Only the exact match -- a SINGLE claiming parent equal to the
        child's OWN declared ``parentAgentId``, naming EXACTLY ONE
        launch identity, equal to the child's own meta ``toolUseId``
        precisely -- resolves ``"claimed"``.
        """

        declared_parent = self._nested_declared_parent(child_id)
        if declared_parent is None:
            return None
        if declared_parent is _INVALID_NESTED_META:
            return NestedClaim(
                child_id,
                "unknown",
                reason=(
                    "nested metadata is present but could not be read "
                    "or parsed as a JSON object, or declares a parent "
                    "that fails the producer's required invariants "
                    "(spawnDepth, isFork, or canonical parentAgentId "
                    "syntax)"
                ),
            )
        assert isinstance(declared_parent, str)
        if self.subagents_dir is None:
            return NestedClaim(
                child_id, "unknown", reason="no subagents directory"
            )

        meta_tool_use_id = spawn_tool_use_id(
            self.subagents_dir / f"agent-{child_id}.jsonl",
            _read=self._read_text_for,
        )
        if meta_tool_use_id is None:
            return NestedClaim(
                child_id,
                "unknown",
                parent_agent_id=declared_parent,
                reason="child's own meta.json carries no usable toolUseId",
            )

        # INFRA-378 correction 0c0b1589 (P2): ``_nested_claimants_full``
        # is now memoized and its returned mapping is SHARED across
        # every child's claim resolution for this snapshot -- it must
        # never be mutated here. The declared parent's absence from it
        # (no transcript file for it at all) needs no synthetic entry:
        # ``claiming_parents`` below only ever considers KEYS the
        # mapping already carries, so a missing declared parent simply
        # never appears among them, exactly as a ``{}`` entry would
        # have produced.
        claimants_by_parent = self._nested_claimants_full()

        claiming_parents = sorted(
            parent
            for parent, launches in claimants_by_parent.items()
            if child_id in launches
        )
        if len(claiming_parents) > 1:
            conflicting: set[str] = set()
            for parent in claiming_parents:
                conflicting.update(claimants_by_parent[parent].get(child_id, set()))
            return NestedClaim(
                child_id,
                "ambiguous",
                parent_agent_id=declared_parent,
                reason=(
                    "child id claimed by more than one nested parent "
                    "transcript: " + ", ".join(claiming_parents)
                ),
                conflicting_tool_use_ids=frozenset(conflicting),
                conflicting_parent_ids=frozenset(claiming_parents),
            )
        if len(claiming_parents) == 1:
            parent = claiming_parents[0]
            candidate_ids = claimants_by_parent[parent].get(child_id, set())
            if parent != declared_parent:
                return NestedClaim(
                    child_id,
                    "unknown",
                    parent_agent_id=declared_parent,
                    reason=(
                        "parent mismatch: nested parent transcript "
                        f"{parent!r} claims this child's toolUseId, but "
                        f"the child's own declared parentAgentId is "
                        f"{declared_parent!r}"
                    ),
                )
            if len(candidate_ids) != 1:
                # Correction 898f9f48 (P1): exact SINGLETON launch
                # identity is required, never mere membership -- a
                # declared parent that launches this same child with
                # BOTH the expected id and a second, conflicting one is
                # contradictory launch evidence, never silently
                # resolved by picking the one that happens to match.
                return NestedClaim(
                    child_id,
                    "ambiguous",
                    parent_agent_id=parent,
                    reason=(
                        "declared nested parent transcript names more "
                        "than one launch identity for this child"
                    ),
                    conflicting_tool_use_ids=frozenset(candidate_ids),
                    conflicting_parent_ids=frozenset({parent}),
                )
            (only_id,) = candidate_ids
            if only_id != meta_tool_use_id:
                return NestedClaim(
                    child_id,
                    "unknown",
                    parent_agent_id=parent,
                    reason=(
                        "nested parent transcript does not evidence the "
                        "child's own meta toolUseId"
                    ),
                )
            return NestedClaim(
                child_id,
                "claimed",
                parent_agent_id=parent,
                tool_use_id=meta_tool_use_id,
            )

        # No transcript evidences a launch for this child at all --
        # report against the DECLARED parent specifically, distinguishing
        # a missing transcript from an unreadable one from one that
        # simply never mentions this child (Merger correction 0fdf2dad's
        # None-vs-{} distinction, reused here).
        declared_path = self._validated_agent_path(declared_parent)
        if declared_path is None or not self._lexists_for(declared_path):
            reason = "nested parent transcript missing"
        elif not self._parent_index_for(declared_path).readable:
            reason = "nested parent transcript unreadable"
        else:
            reason = (
                "nested parent transcript does not evidence the "
                "child's own meta toolUseId"
            )
        return NestedClaim(
            child_id, "unknown", parent_agent_id=declared_parent, reason=reason
        )

    def nested_evidence(self, child_ids: Iterable[str]) -> NestedEvidence:
        """Resolve every nested claim among ``child_ids`` into the
        binding-ready shapes :meth:`~hermes_orchestrator.lead_children
        .LeadChildTracker.reconcile_stale_children` needs (INFRA-378).

        For each id, :meth:`_resolve_nested_claim` decides:

        * ``None`` (no ``parentAgentId``) -- skipped entirely;
        * ``"claimed"`` -- contributes ``{child_id: {tool_use_id}}`` to
          ``launch_bindings`` (the confirmed launch evidence), and, when
          that SAME confirmed parent's transcript also evidences a
          ``<task-notification>`` for this child, ``{child_id:
          {tool_use_id, ...}}`` to ``notification_bindings`` too --
          exactly :func:`scan_notification_invocations`'s own shape,
          scoped to that one parent transcript;
        * ``"ambiguous"`` -- contributes ``{child_id:
          conflicting_tool_use_ids}`` to ``ambiguous``, and nothing to
          either binding map;
        * ``"unknown"`` -- contributes to neither map at all; the
          caller's ordinary evidence fallback (a meta.json with no
          resolvable transcript is present-but-unattributable) already
          covers it, so binding nothing here is the correct, conservative
          no-op.
        """

        launch: dict[str, frozenset[str]] = {}
        notifications: dict[str, frozenset[str]] = {}
        ambiguous: dict[str, frozenset[str]] = {}
        ambiguous_parent_ids: dict[str, frozenset[str]] = {}
        ambiguous_reasons: dict[str, str] = {}
        for child_id in child_ids:
            claim = self._resolve_nested_claim(child_id)
            if claim is None:
                continue
            if claim.status == "ambiguous":
                ambiguous[child_id] = claim.conflicting_tool_use_ids
                ambiguous_parent_ids[child_id] = claim.conflicting_parent_ids
                if claim.reason:
                    ambiguous_reasons[child_id] = claim.reason
                continue
            if claim.status != "claimed":
                continue
            assert claim.parent_agent_id is not None
            assert claim.tool_use_id is not None
            assert self.subagents_dir is not None
            launch[child_id] = frozenset({claim.tool_use_id})
            parent_path = self._validated_agent_path(claim.parent_agent_id)
            # INFRA-378 correction 0c0b1589 (P2) / Packet 3: derived
            # from the SAME cached, single-traversal
            # :meth:`_parent_index_for` result ``observe`` itself
            # consults for this parent -- never a second, independent
            # re-parse of the identical transcript text, and never a
            # separate pass for launches vs. notifications.
            records = (
                self._parent_index_for(parent_path).notification_records
                if parent_path is not None
                else {}
            )
            notif_ids = {
                record.tool_use_id
                for record in records.get(child_id, ())
                if record.tool_use_id
            }
            if notif_ids:
                notifications[child_id] = frozenset(notif_ids)
        return NestedEvidence(
            launch_bindings=launch,
            notification_bindings=notifications,
            ambiguous=ambiguous,
            ambiguous_parent_ids=ambiguous_parent_ids,
            ambiguous_reasons=ambiguous_reasons,
        )
