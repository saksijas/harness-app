"""Native-agent cost/delivery baseline scorecard (INFRA-305).

INFRA-305 asks for a controlled baseline that "accounts for all root and
descendant model/tool use, cached/uncached context, retries,
orchestration/control turns, tests, wall time, host resources and human
rescues" without standing up a telemetry service. This module is the
read-only "small scorecard" half of that: it reuses two evidence sources
that already exist on disk --

* Claude Code's own transcript JSONL for token/model accounting
  (:func:`scan_usage`, :func:`child_transcripts`);
* the durable sqlite journal (``events`` and the per-feature tables it
  feeds) for everything about delivery, human intervention, launches,
  recovery, verification, and compute attribution
  (:func:`build_scorecard`).

Nothing here writes to the database or to any transcript. Every counter
degrades to ``0``/``None`` when its table or file is empty rather than
raising, and :attr:`Scorecard.notes` records why a section is empty or
which heuristic was used to scope it -- there is no dedicated CLI here;
callers read the dataclasses or ``as_dict()`` for JSON.

Child transcript discovery (verified read-only against a live profile's
``projects`` directory, ``9eec08d5-fdb3-449d-ad31-f635d5abfd23`` under
``~/.claude-max-c``): a lead session's own transcript is
``<config_dir>/projects/<project-slug>/<session_id>.jsonl``, and Claude
Code keeps every subagent's OWN transcript alongside it at
``<config_dir>/projects/<project-slug>/<session_id>/subagents/
agent-<agent_id>.jsonl`` (a sibling ``agent-<agent_id>.meta.json`` and,
independently, a ``tool-results`` directory also live under that same
per-session directory, but neither is a transcript). The ``agent_id`` in
the filename is the lifecycle id ``lead_children.child_id`` /
``lead_child_invocations.child_id`` already use, so it is the join key
back to the durable ledger. :func:`child_transcripts` globs exactly this
shape.

RequestId dedupe rule (verified against the same live transcripts): a
single logical API request can appear on SEVERAL ``type: "assistant"``
lines sharing one ``requestId`` -- Claude Code streams intermediate
assistant records as a turn progresses, and each carries whatever
``message.usage`` was known at that moment. Early lines under a
``requestId`` under-report (for example ``output_tokens: 2`` while the
turn is still emitting a thinking block); the LAST line written for that
``requestId`` carries the complete, final usage (full ``output_tokens``,
``output_tokens_details.thinking_tokens``, ``server_tool_use``, and so
on). :func:`scan_usage` therefore keeps, per ``requestId``, only the
usage object from the line most recently seen in file order, and sums
across distinct ``requestId`` values -- never summing every line, which
would multiply-count one request's tokens by however many streamed
updates it produced.

Compute/recovery attribution (Sol correction ffeb367f, reviewed commit
b852df1): the first slice windowed every transcript/event to the
issue's own wall-clock span and summed whatever fell inside it. That
silently double-charges concurrent issues sharing a session (an
independent probe's receipt, a control-root's usage) and silently
zero-fills a missing/unreadable transcript as "measured, nothing spent".
This slice replaces window-summing with positive attribution wherever
the schema supports a durable join, and an explicit ``missing`` /
``shared`` / ``foreign`` classification (see :class:`UsageScan`,
:func:`issue_sessions`, :func:`expected_descendants`,
:func:`attributed_descendants`, and :class:`ComputeAccount`) everywhere
it does not. ``verification_receipts`` carries no issue/candidate
column at all (see ``cli.py``'s ``_derived_test_results``, which already
declines to read it for this reason) so verification cost is NEVER
attributed to an issue here either -- it is reported, with its
duration, under ``verification.unattributed_*``. Rotation and stall
recovery similarly move from pending-queue occupancy and a
substring-matched "next event" fallback to durable event-ledger outcomes
paired only through their own owning identity (handoff, consultation,
predicate key) -- see :func:`_build_launches` and
:func:`_build_recovery`.

Coverage completeness / format recognition / stall attribution (Sol
correction e6af3889, reviewed commit b641822): the previous slice let a
``"partial"`` transcript scan count toward "measured" coverage, let
:class:`Coverage.complete` ignore that reviewer/control-root usage is
never represented in these transcripts, and let :func:`scan_usage`
silently treat a foreign transcript format's usage records (Codex's
``event_msg``/``token_count`` envelope, for one) as innocuous, non-usage
lines -- reporting a genuinely unmeasured transcript as "measured,
zero". :class:`Coverage.complete` is now true only when every expected
root/descendant is supplied and cleanly ``"measured"`` (never
``"partial"``) AND reviewer/control roots are covered -- which they
never are yet, so ``complete`` is always ``False`` today; the narrower
:attr:`Coverage.implementation_roots_complete` /
:attr:`Coverage.descendants_complete` flags say whether the
IMPLEMENTATION transcripts alone are fully measured. :func:`scan_usage`
now recognizes a small set of foreign-but-usage-bearing record shapes
and counts them as ``unsupported_records`` -- ``status="unsupported"``
when nothing else was measured (never a measured zero), ``"partial"``
when some genuine usage was also measured. Stall consultations/remedies
similarly move from "every project row inside this issue's wall-clock
window" (which double-charges overlapping same-project issues and
invents a zero-duration remedy from a single ``executed_at`` instant)
to positive ledger-identity attribution, with an explicit
``RecoverySection.unattributed_recovery`` for rows that name none --
see :func:`_stall_recovery_intervals`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from hermes_orchestrator.db import Database
from hermes_orchestrator.transcript_lines import GuardedLines, iter_lines

#: control_operations.kind values that are routine housekeeping receipts
#: rather than evidence of a human-visible outcome (INFRA-305 scope note:
#: "children.refill/children.completed receipts are non-actionable
#: noise; review.settled/merge.activated are actionable").
_NON_ACTIONABLE_CONTROL_KINDS = frozenset({"children.refill", "children.completed"})


def _control_operation_actionable(kind: str, result_json: object) -> bool:
    """Whether one ``control_operations`` row is evidence of a human-
    visible outcome. Every kind outside :data:`_NON_ACTIONABLE_CONTROL_
    KINDS` is; a ``children.refill`` receipt is too exactly when it
    carries a non-empty ``selected`` list (INFRA-313: the graph's own
    selection for the Builder slot the settled execution freed -- a
    directive to act on, not housekeeping). A malformed
    ``result_json`` never raises: it reads as carrying no selection."""

    if kind not in _NON_ACTIONABLE_CONTROL_KINDS:
        return True
    if kind != "children.refill":
        return False
    try:
        result = json.loads(str(result_json)) if result_json is not None else {}
    except ValueError:
        return False
    if not isinstance(result, dict):
        return False
    selected = result.get("selected")
    return isinstance(selected, list) and len(selected) > 0

#: reviews.state values that represent a failed or abandoned delivery
#: attempt rather than an in-progress or successful one.
_FAILED_REVIEW_STATES = frozenset(
    {"rejected", "superseded", "stale", "qa_rejected"}
)

#: subagent_packets.state values that represent a failed or abandoned
#: packet attempt.
_FAILED_PACKET_STATES = frozenset({"failed", "rejected"})

#: resource_samples.pressure is a plain TEXT enum with no built-in
#: ordering; this is the ordinal severity order the host's own governor
#: uses (green is calmest, red is worst).
_PRESSURE_ORDER = {"green": 0, "yellow": 1, "red": 2}

#: Actors whose events on an issue's evidence count as a human
#: rescue/intervention rather than autonomous orchestration.
_OPERATOR_ACTORS = ("operator", "operator-breakglass")

#: Ownership events opening a rotation attempt on a ``handoff`` --
#: closed only by that same aggregate's ``lead_rotation.completed``
#: (see ``lead_rotation.py``'s ``_journal_completed``).
_ROTATION_OPEN_EVENT_TYPES = ("lead_rotation.attempt", "lead_rotation.takeover")
_ROTATION_COMPLETED_EVENT_TYPE = "lead_rotation.completed"

_EMPTY_TRANSCRIPTS: Mapping[str, Path] = MappingProxyType({})


def _int(value: object) -> int:
    """Coerce a JSON-decoded numeric field to ``int``, tolerating
    ``None``, floats, and anything else malformed as ``0``."""

    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


def _parse_ts(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp string tolerantly; anything else
    (missing, malformed, wrong type) is ``None`` rather than raised."""

    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


# --------------------------------------------------------------------
# Section 1: transcript usage accounting
# --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UsageTotals:
    """Deduped token/model accounting for one transcript (or a merged
    set of transcripts -- see :func:`_merge_usage`)."""

    requests: int
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    cache_creation_1h: int
    cache_creation_5m: int
    thinking_tokens: int
    models: tuple[str, ...]
    first_at: str | None
    last_at: str | None

    @classmethod
    def empty(cls) -> UsageTotals:
        return cls(0, 0, 0, 0, 0, 0, 0, 0, (), None, None)

    def as_dict(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
            "cache_creation_1h": self.cache_creation_1h,
            "cache_creation_5m": self.cache_creation_5m,
            "thinking_tokens": self.thinking_tokens,
            "models": list(self.models),
            "first_at": self.first_at,
            "last_at": self.last_at,
        }


#: :attr:`UsageScan.status` -- see :func:`scan_usage` for exactly which
#: condition produces which value. ``missing``/``unreadable``/
#: ``unsupported`` NEVER count as measured (Sol corrections ffeb367f
#: C04 and e6af3889): a scorecard reader must be able to tell
#: "genuinely spent nothing" from "we don't know". ``unsupported`` is
#: the format-recognition case: every record was a foreign transcript
#: shape scan_usage cannot account (Codex's ``event_msg``/
#: ``token_count`` envelope, for one) -- never reported as a measured
#: zero.
UsageScanStatus = Literal[
    "measured", "missing", "unreadable", "partial", "unsupported"
]

#: :func:`scan_usage` recognizes exactly one supported usage format --
#: Claude Code's ``type: "assistant"`` record with a ``message.usage``
#: object. A record with a DIFFERENT shape that still carries
#: usage-like data is a foreign format, not an innocuous line: it must
#: count toward ``unsupported_records`` rather than being silently
#: ignored (Sol correction e6af3889). This is the small, documented set
#: of top-level ``type`` values known to name such a foreign
#: usage-bearing envelope -- currently just Codex CLI's ``event_msg``
#: (whose ``payload.type`` further narrows to ``"token_count"``, also
#: checked explicitly below). Extend this set only when a concrete
#: foreign transcript format is identified, the same way ``event_msg``
#: was.
FOREIGN_USAGE_EVENT_TYPES = frozenset({"event_msg"})


def _carries_foreign_usage(record: Mapping[str, Any]) -> bool:
    """True when ``record`` is not a Claude Code assistant usage line
    but still carries usage-like data in a shape :func:`scan_usage`
    recognizes as a different, unsupported transcript format (Sol
    correction e6af3889) -- Codex CLI's ``event_msg``/``token_count``
    envelope, any top-level ``usage``/``token_count``/``tokens`` object,
    or a ``type`` in :data:`FOREIGN_USAGE_EVENT_TYPES`. A record that
    matches none of these is truly innocuous (user/tool_result/system/
    queue-operation lines without usage data) and stays ignored.

    Defensive (Sol correction c2d3c500, reviewed commit 689588e):
    ``record_type`` is membership-tested against
    :data:`FOREIGN_USAGE_EVENT_TYPES`, a ``frozenset``, so it is
    checked as a ``str`` first -- an unhashable ``type`` (a list or
    dict from valid-but-malformed JSON such as ``{"type": []}``) would
    otherwise raise ``TypeError`` here and abort the whole scan.
    :func:`scan_usage` already reclassifies a non-string ``type`` as
    ``malformed_lines`` before a record ever reaches this function;
    this check is defense in depth, never a substitute for that
    explicit one."""

    record_type = record.get("type")
    if isinstance(record_type, str) and record_type in FOREIGN_USAGE_EVENT_TYPES:
        return True
    for key in ("usage", "token_count", "tokens"):
        if isinstance(record.get(key), dict):
            return True
    payload = record.get("payload")
    return isinstance(payload, dict) and payload.get("type") == "token_count"


@dataclass(frozen=True, slots=True)
class UsageScan:
    """One transcript's usage accounting plus how much of it could
    actually be read. ``totals`` is always whatever was parseable, even
    when ``status`` is ``"partial"``; it is :meth:`UsageTotals.empty`
    for ``"missing"``/``"unreadable"``/``"unsupported"`` (Sol
    correction e6af3889: an unrecognized transcript format is treated
    like missing evidence, never a measured zero)."""

    totals: UsageTotals
    status: UsageScanStatus
    malformed_lines: int
    unsupported_records: int
    path: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "totals": self.totals.as_dict(),
            "status": self.status,
            "malformed_lines": self.malformed_lines,
            "unsupported_records": self.unsupported_records,
            "path": self.path,
        }


def _empty_scan(path: str = "") -> UsageScan:
    return UsageScan(UsageTotals.empty(), "missing", 0, 0, path)


def scan_usage(
    transcript_path: Path,
    *,
    since: str | None = None,
    until: str | None = None,
) -> UsageScan:
    """Tolerant, deduped usage accounting for one transcript JSONL.

    A missing file is ``status="missing"``; any other read failure
    (permission, a directory, ...) is ``status="unreadable"`` -- both
    carry :meth:`UsageTotals.empty` and NEVER count as measured. Every
    line of a readable file is parsed independently: a line that is not
    valid JSON increments ``malformed_lines`` and is skipped; valid
    JSON whose ``type`` field is present but not a string -- a list,
    dict, number, or JSON null, e.g. ``{"type": []}`` (Sol correction
    c2d3c500, reviewed commit 689588e) -- is likewise ``malformed_lines``
    and skipped before any set-membership or shape check runs on it,
    since it is an invalid envelope rather than an ignorable
    non-assistant record; a ``type: "assistant"`` record missing a
    usable ``message.usage`` object or ``requestId`` increments
    ``unsupported_records`` and is skipped. A record whose ``type`` is
    NOT ``"assistant"`` but that still :func:`_carries_foreign_usage`
    (Sol correction e6af3889 -- Codex's ``event_msg``/``token_count``
    envelope, a top-level ``usage``/``token_count``/``tokens`` object,
    or a type in :data:`FOREIGN_USAGE_EVENT_TYPES`) ALSO increments
    ``unsupported_records`` and is skipped: it is a different,
    unrecognized usage format, not innocuous. Any other valid record
    (user/tool_result/system/queue-operation lines with no usage-like
    shape) is truly not a usage line and affects neither counter. The
    per-record classification is further wrapped in a narrow
    ``except Exception`` that also counts as ``malformed_lines`` --
    defense in depth for a record shape none of the explicit checks
    anticipated, never a substitute for them. Only ``type: "assistant"``
    records carrying both a ``requestId`` and a ``message.usage``
    object are counted, deduped per the module docstring's requestId
    rule (last occurrence in file order wins). A readable file that
    yields zero ``malformed_lines``/
    ``unsupported_records`` is ``status="measured"`` whether or not it
    had any usage lines (a genuine, distinguishable zero); one that
    yields at least one AND still measured at least one usage line is
    ``status="partial"`` -- still summing whatever WAS parseable, never
    discarding it. One that yields ``unsupported_records`` and measured
    NOTHING (no recognized usage line at all) is ``status="unsupported"``
    -- the whole transcript is an unrecognized format, so it is treated
    like missing evidence rather than a measured zero.

    ``first_at``/``last_at`` span every usage-bearing line observed
    (including earlier, superseded occurrences of a repeated
    ``requestId``), since those still mark real transcript activity.
    """

    # INFRA-612: streamed one line at a time -- a 120 MB transcript is
    # never held whole. A read error part way through is "unreadable",
    # exactly as a read error up front always was.
    try:
        lines = GuardedLines(iter_lines(transcript_path))
    except FileNotFoundError:
        return UsageScan(UsageTotals.empty(), "missing", 0, 0, str(transcript_path))
    except OSError:
        return UsageScan(UsageTotals.empty(), "unreadable", 0, 0, str(transcript_path))

    latest: dict[str, tuple[dict[str, Any], str | None]] = {}
    order: list[str] = []
    first_at: str | None = None
    last_at: str | None = None
    malformed_lines = 0
    unsupported_records = 0

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            malformed_lines += 1
            continue
        if not isinstance(record, dict):
            malformed_lines += 1
            continue
        record_type = record.get("type")
        if "type" in record and not isinstance(record_type, str):
            # A ``type`` field is present but is not a string (a list,
            # dict, number, or JSON null) -- valid JSON, but an invalid
            # envelope shape, not an ignorable non-assistant record
            # (Sol correction c2d3c500, reviewed commit 689588e). This
            # must be classified before any set-membership or shape
            # check runs on it, and counts as malformed, never as
            # innocuous or unsupported.
            malformed_lines += 1
            continue
        try:
            if record_type != "assistant":
                if _carries_foreign_usage(record):
                    # A foreign transcript format's usage-bearing record
                    # (Sol correction e6af3889) -- Codex's event_msg/
                    # token_count, a top-level usage/token_count/tokens
                    # object, or a known foreign event type. Not this
                    # format's currency: unsupported, never innocuous.
                    unsupported_records += 1
                # Otherwise a genuinely innocuous, valid record type
                # (user/system/summary/tool_result/queue-operation/...):
                # not a usage line, and not malformed or unsupported.
                continue
            message = record.get("message")
            if not isinstance(message, dict):
                unsupported_records += 1
                continue
            usage = message.get("usage")
            if not isinstance(usage, dict):
                unsupported_records += 1
                continue
            request_id = record.get("requestId")
            if not isinstance(request_id, str) or not request_id:
                unsupported_records += 1
                continue

            timestamp = record.get("timestamp")
            if since is not None or until is not None:
                # Window the account to one delivery: a lead (and its
                # children) serve many issues over a session, so usage
                # outside the issue's own wall-clock window is not this
                # delivery's cost. A usage line with no parseable
                # timestamp cannot be placed and is excluded when a
                # window is requested.
                moment = (
                    _parse_ts(timestamp) if isinstance(timestamp, str) else None
                )
                if moment is None:
                    continue
                lower = _parse_ts(since) if since else None
                upper = _parse_ts(until) if until else None
                if lower is not None and moment < lower:
                    continue
                if upper is not None and moment > upper:
                    continue
            if isinstance(timestamp, str) and timestamp:
                if first_at is None or timestamp < first_at:
                    first_at = timestamp
                if last_at is None or timestamp > last_at:
                    last_at = timestamp

            model = message.get("model")
            if request_id not in latest:
                order.append(request_id)
            latest[request_id] = (
                usage,
                model if isinstance(model, str) else None,
            )
        except Exception:
            # Defense in depth (Sol correction c2d3c500, reviewed commit
            # 689588e): every field this block inspects is type-checked
            # before use above, so this should never fire in practice.
            # It exists only so an unforeseen record shape degrades to
            # a malformed line instead of aborting the whole scan --
            # never a substitute for the explicit checks above.
            malformed_lines += 1
            continue
    if lines.failed is not None:
        return UsageScan(UsageTotals.empty(), "unreadable", 0, 0, str(transcript_path))

    input_tokens = output_tokens = 0
    cache_read = cache_creation = cache_1h = cache_5m = thinking = 0
    models_seen: list[str] = []
    models_set: set[str] = set()

    for request_id in order:
        usage, model = latest[request_id]
        input_tokens += _int(usage.get("input_tokens"))
        output_tokens += _int(usage.get("output_tokens"))
        cache_read += _int(usage.get("cache_read_input_tokens"))
        cache_creation += _int(usage.get("cache_creation_input_tokens"))
        creation = usage.get("cache_creation")
        if isinstance(creation, dict):
            cache_1h += _int(creation.get("ephemeral_1h_input_tokens"))
            cache_5m += _int(creation.get("ephemeral_5m_input_tokens"))
        details = usage.get("output_tokens_details")
        if isinstance(details, dict):
            thinking += _int(details.get("thinking_tokens"))
        if model is not None and model not in models_set:
            models_set.add(model)
            models_seen.append(model)

    totals = UsageTotals(
        requests=len(order),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=cache_creation,
        cache_creation_1h=cache_1h,
        cache_creation_5m=cache_5m,
        thinking_tokens=thinking,
        models=tuple(models_seen),
        first_at=first_at,
        last_at=last_at,
    )
    if order:
        # At least one usage line was actually measured: any remaining
        # malformed/unsupported lines make the read "partial", never
        # "unsupported" -- some of this transcript's currency WAS this
        # format.
        status: UsageScanStatus = (
            "partial" if (malformed_lines or unsupported_records) else "measured"
        )
    elif unsupported_records:
        # Nothing recognized was measured, and at least one record
        # carried foreign usage-like data: the whole transcript is an
        # unrecognized format (Sol correction e6af3889) -- never a
        # measured zero.
        status = "unsupported"
    elif malformed_lines:
        status = "partial"
    else:
        status = "measured"
    return UsageScan(
        totals=totals,
        status=status,
        malformed_lines=malformed_lines,
        unsupported_records=unsupported_records,
        path=str(transcript_path),
    )


def _merge_usage(totals: Iterable[UsageTotals]) -> UsageTotals:
    """Sum several already-deduped :class:`UsageTotals` (one per
    transcript) into one. Cross-transcript requestId collisions are not
    deduped here: each transcript is a distinct agent/session and the
    Claude API's requestId space is per-session, so a collision across
    two different transcripts is not the same streamed request the
    module docstring's dedupe rule is about."""

    items = list(totals)
    if not items:
        return UsageTotals.empty()

    models_seen: list[str] = []
    models_set: set[str] = set()
    for item in items:
        for model in item.models:
            if model not in models_set:
                models_set.add(model)
                models_seen.append(model)

    first_candidates = [item.first_at for item in items if item.first_at]
    last_candidates = [item.last_at for item in items if item.last_at]

    return UsageTotals(
        requests=sum(item.requests for item in items),
        input_tokens=sum(item.input_tokens for item in items),
        output_tokens=sum(item.output_tokens for item in items),
        cache_read_input_tokens=sum(
            item.cache_read_input_tokens for item in items
        ),
        cache_creation_input_tokens=sum(
            item.cache_creation_input_tokens for item in items
        ),
        cache_creation_1h=sum(item.cache_creation_1h for item in items),
        cache_creation_5m=sum(item.cache_creation_5m for item in items),
        thinking_tokens=sum(item.thinking_tokens for item in items),
        models=tuple(models_seen),
        first_at=min(first_candidates) if first_candidates else None,
        last_at=max(last_candidates) if last_candidates else None,
    )


def child_transcripts(
    profile_config_dir: Path, session_id: str
) -> tuple[Path, ...]:
    """Every subagent transcript Claude Code kept for ``session_id``.

    Matches ``projects/*/<session_id>/subagents/agent-*.jsonl`` under
    ``profile_config_dir`` -- see the module docstring for how this
    layout was verified read-only against a live profile. An absent or
    unreadable directory tree yields an empty tuple, never an
    exception. Results are sorted by path for determinism.
    """

    pattern = f"projects/*/{session_id}/subagents/agent-*.jsonl"
    try:
        matches = [p for p in profile_config_dir.glob(pattern) if p.is_file()]
    except OSError:
        return ()
    return tuple(sorted(matches))


# --------------------------------------------------------------------
# Section 2: durable-journal scorecard
# --------------------------------------------------------------------


def _rows(database: Database, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
    return list(database.execute(sql, params).fetchall())


def _in_clause(values: Iterable[str]) -> tuple[str, tuple[str, ...]]:
    """Build a safe ``IN (?, ?, ...)`` fragment; the empty case is the
    caller's job to special-case (an empty ``IN ()`` is invalid SQL and,
    worse, would silently mean "matches nothing" rather than "no filter
    was requested")."""

    items = tuple(values)
    placeholders = ", ".join("?" for _ in items)
    return f"({placeholders})", items


@dataclass(frozen=True, slots=True)
class DeliverySection:
    candidates_submitted: int
    reviews_by_state: tuple[tuple[str, int], ...]
    correction_rounds: int
    correction_packets: int
    merged_review_id: str | None
    merge_sha: str | None
    settled_at: str | None
    activated_generation: int | None
    admitted: bool
    completed: bool
    failed_or_abandoned_reviews: int
    failed_or_abandoned_packets: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "candidates_submitted": self.candidates_submitted,
            "reviews_by_state": dict(self.reviews_by_state),
            "correction_rounds": self.correction_rounds,
            "correction_packets": self.correction_packets,
            "merged_review_id": self.merged_review_id,
            "merge_sha": self.merge_sha,
            "settled_at": self.settled_at,
            "activated_generation": self.activated_generation,
            "admitted": self.admitted,
            "completed": self.completed,
            "failed_or_abandoned_reviews": self.failed_or_abandoned_reviews,
            "failed_or_abandoned_packets": self.failed_or_abandoned_packets,
        }


@dataclass(frozen=True, slots=True)
class HumanSection:
    operator_decisions: int
    operator_actor_events: int
    assignment_replay_holds: int
    assignment_replay_releases: int
    residual_dispositions: int
    coordination_seconds: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "operator_decisions": self.operator_decisions,
            "operator_actor_events": self.operator_actor_events,
            "assignment_replay_holds": self.assignment_replay_holds,
            "assignment_replay_releases": self.assignment_replay_releases,
            "residual_dispositions": self.residual_dispositions,
            "coordination_seconds": self.coordination_seconds,
        }


@dataclass(frozen=True, slots=True)
class LaunchesSection:
    """Sol correction ffeb367f (C05): rotations are now read from
    ``lead_rotation.py``'s own durable event outcomes (scoped to the
    issue's handoffs), never from ``rotation_queue`` occupancy --
    ``rotation_queue`` is deleted the instant a rotation completes, so
    counting it drops every successful rotation. ``rotations_pending``
    keeps that queue-occupancy signal, but reports it as PENDING state,
    separate from the historical ``rotations_completed`` count."""

    managed_launches: int
    failed_launch_reseats: int
    handoffs: int
    rotations_completed: int
    rotations_pending: int
    rotation_seconds: float
    rotation_pairs_incomplete: int
    duplicate_launch_indicators: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "managed_launches": self.managed_launches,
            "failed_launch_reseats": self.failed_launch_reseats,
            "handoffs": self.handoffs,
            "rotations_completed": self.rotations_completed,
            "rotations_pending": self.rotations_pending,
            "rotation_seconds": self.rotation_seconds,
            "rotation_pairs_incomplete": self.rotation_pairs_incomplete,
            "duplicate_launch_indicators": self.duplicate_launch_indicators,
        }


@dataclass(frozen=True, slots=True)
class RecoveryInterval:
    """One recovery boundary paired ONLY through its owning ledger link
    (a stall consultation's ``asked_at``/``resolved_at``, a remedy
    execution's single ``executed_at``, ...) -- never "the next
    arbitrary tied event" (Sol correction ffeb367f, C05). A missing end
    is reported as ``seconds=None, complete=False`` rather than zero or
    an invented elapsed value."""

    kind: str
    owner_id: str
    started_at: str | None
    ended_at: str | None
    seconds: float | None
    complete: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "owner_id": self.owner_id,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "seconds": self.seconds,
            "complete": self.complete,
        }


@dataclass(frozen=True, slots=True)
class UnattributedRecovery:
    """Stall consultations/remedies observed in this issue's project
    window that name no positive issue/cell/session identity (Sol
    correction e6af3889, packet 4) -- reported here as project/window
    observations, count + intervals, rather than silently duplicated
    into every overlapping same-project issue's own
    ``recovery_intervals``/``recovery_seconds_known``. See
    :func:`_stall_recovery_intervals`."""

    count: int
    intervals: tuple[RecoveryInterval, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "intervals": [interval.as_dict() for interval in self.intervals],
        }


@dataclass(frozen=True, slots=True)
class RecoverySection:
    terminal_wakes: int
    terminal_wake_redeliveries: int
    wake_delivery_redeliveries: int
    control_operations_actionable: int
    control_operations_non_actionable: int
    control_operations_by_kind: tuple[tuple[str, int], ...]
    stall_consultations: int
    stall_remedies: int
    recovery_intervals: tuple[RecoveryInterval, ...]
    recovery_seconds_known: float
    recovery_intervals_incomplete: int
    unattributed_recovery: UnattributedRecovery

    def as_dict(self) -> dict[str, Any]:
        return {
            "terminal_wakes": self.terminal_wakes,
            "terminal_wake_redeliveries": self.terminal_wake_redeliveries,
            "wake_delivery_redeliveries": self.wake_delivery_redeliveries,
            "control_operations_actionable": self.control_operations_actionable,
            "control_operations_non_actionable": (
                self.control_operations_non_actionable
            ),
            "control_operations_by_kind": dict(self.control_operations_by_kind),
            "stall_consultations": self.stall_consultations,
            "stall_remedies": self.stall_remedies,
            "recovery_intervals": [
                interval.as_dict() for interval in self.recovery_intervals
            ],
            "recovery_seconds_known": self.recovery_seconds_known,
            "recovery_intervals_incomplete": self.recovery_intervals_incomplete,
            "unattributed_recovery": self.unattributed_recovery.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class VerificationSection:
    """``verification_receipts`` keys on ``gate_id``/``tree_hash`` with
    no ``issue_id``/``cell_id``/``candidate_sha`` column (see
    ``cli.py``'s ``_derived_test_results``, which already declines to
    read this table for the same reason) -- there is no durable way to
    attribute a receipt to one issue without guessing at a tree match.
    Every window-scoped receipt is therefore reported here as
    unattributed, with its duration, and is NEVER summed into an
    issue's own cost (Sol correction ffeb367f, C04)."""

    unattributed_receipts: int
    unattributed_duration_seconds: float
    repeated_verification: int
    packets_by_tier_effort_state: tuple[tuple[str, str, str, int], ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "unattributed_receipts": self.unattributed_receipts,
            "unattributed_duration_seconds": self.unattributed_duration_seconds,
            "repeated_verification": self.repeated_verification,
            "packets_by_tier_effort_state": [
                {"model_tier": tier, "effort": effort, "state": state, "count": count}
                for tier, effort, state, count in self.packets_by_tier_effort_state
            ],
        }


#: A root/descendant's attribution class -- see :class:`ComputeAccount`.
#: ``attributed``: this issue's own cost. ``shared``: the session/child
#: served more than one issue and cannot be split further; reported
#: separately, never as this issue's cost. ``foreign``: positively
#: identified as ANOTHER issue's child; excluded from both totals.
#: ``missing``: no readable transcript evidence at all.
Attribution = Literal["attributed", "shared", "foreign", "missing"]


@dataclass(frozen=True, slots=True)
class SessionRef:
    """One root (lead) session that may have spent compute on an issue
    -- see :func:`issue_sessions`."""

    cell_id: str
    session_id: str
    role: Literal["incumbent", "replacement", "assignment"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "cell_id": self.cell_id,
            "session_id": self.session_id,
            "role": self.role,
        }


@dataclass(frozen=True, slots=True)
class RootAccount:
    session_id: str
    cell_id: str
    role: str
    attribution: Attribution
    scan: UsageScan

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "cell_id": self.cell_id,
            "role": self.role,
            "attribution": self.attribution,
            "scan": self.scan.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class DescendantAccount:
    child_id: str
    session_id: str
    attribution: Attribution
    scan: UsageScan

    def as_dict(self) -> dict[str, Any]:
        return {
            "child_id": self.child_id,
            "session_id": self.session_id,
            "attribution": self.attribution,
            "scan": self.scan.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class Coverage:
    """Sol correction e6af3889: ``measured_roots``/``measured_descendants``
    now count ONLY scans with ``status="measured"`` -- a ``"partial"``
    scan is real evidence of a gap and is counted separately, in
    ``partial_roots``/``partial_descendants``, never folded into
    "measured". :attr:`implementation_roots_complete` and
    :attr:`descendants_complete` are the narrower flags: every expected
    implementation root (respectively descendant) is supplied AND
    cleanly ``"measured"``, none ``"partial"``/missing/unsupported.
    :attr:`complete` additionally requires :attr:`reviewer_control_roots`
    to be covered -- it never is with these transcripts, so ``complete``
    is ``False`` whenever ``reviewer_control_roots == "not_covered"``,
    even when both narrower flags are ``True``."""

    expected_roots: int
    supplied_roots: int
    measured_roots: int
    partial_roots: int
    expected_descendants: int
    supplied_descendants: int
    measured_descendants: int
    partial_descendants: int
    foreign_descendants_excluded: int
    implementation_roots_complete: bool
    descendants_complete: bool
    reviewer_control_roots: Literal["not_covered"]
    complete: bool
    gaps: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "expected_roots": self.expected_roots,
            "supplied_roots": self.supplied_roots,
            "measured_roots": self.measured_roots,
            "partial_roots": self.partial_roots,
            "expected_descendants": self.expected_descendants,
            "supplied_descendants": self.supplied_descendants,
            "measured_descendants": self.measured_descendants,
            "partial_descendants": self.partial_descendants,
            "foreign_descendants_excluded": self.foreign_descendants_excluded,
            "implementation_roots_complete": self.implementation_roots_complete,
            "descendants_complete": self.descendants_complete,
            "reviewer_control_roots": self.reviewer_control_roots,
            "complete": self.complete,
            "gaps": list(self.gaps),
        }


@dataclass(frozen=True, slots=True)
class ComputeAccount:
    """The issue's compute cost, reconciled against expected evidence
    rather than summed over a time window (Sol correction ffeb367f,
    C04). Only :attr:`attributed` is the delivery's own cost;
    :attr:`shared` is real spend that cannot be split between the
    issues that shared it and is reported separately; a descendant
    positively identified as another issue's child is excluded from
    both (see :class:`Coverage.foreign_descendants_excluded`)."""

    roots: tuple[RootAccount, ...]
    descendants: tuple[DescendantAccount, ...]
    attributed: UsageTotals
    shared: UsageTotals
    coverage: Coverage

    def as_dict(self) -> dict[str, Any]:
        return {
            "roots": [root.as_dict() for root in self.roots],
            "descendants": [d.as_dict() for d in self.descendants],
            "attributed": self.attributed.as_dict(),
            "shared": self.shared.as_dict(),
            "coverage": self.coverage.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class WallSection:
    first_at: str | None
    last_at: str | None
    elapsed_seconds: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "first_at": self.first_at,
            "last_at": self.last_at,
            "elapsed_seconds": self.elapsed_seconds,
        }


@dataclass(frozen=True, slots=True)
class HostSection:
    samples: int
    max_pressure: str | None
    min_available_memory_bytes: int | None
    max_managed_rss_bytes: int | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "samples": self.samples,
            "max_pressure": self.max_pressure,
            "min_available_memory_bytes": self.min_available_memory_bytes,
            "max_managed_rss_bytes": self.max_managed_rss_bytes,
        }


@dataclass(frozen=True, slots=True)
class Scorecard:
    """One issue's controlled native-agent baseline (INFRA-305)."""

    project_key: str
    issue_id: str
    generated_at: str
    delivery: DeliverySection
    human: HumanSection
    launches: LaunchesSection
    recovery: RecoverySection
    verification: VerificationSection
    compute: ComputeAccount
    wall: WallSection
    host: HostSection
    notes: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "generated_at": self.generated_at,
            "delivery": self.delivery.as_dict(),
            "human": self.human.as_dict(),
            "launches": self.launches.as_dict(),
            "recovery": self.recovery.as_dict(),
            "verification": self.verification.as_dict(),
            "compute": self.compute.as_dict(),
            "wall": self.wall.as_dict(),
            "host": self.host.as_dict(),
            "notes": list(self.notes),
        }


def _issue_aggregate_ids(database: Database, issue_id: str) -> tuple[str, ...]:
    """Every ``events.aggregate_id`` known to belong to ``issue_id``.

    The journal has no single "events for this issue" index: most rows
    tie back to the issue only through another table's own primary key
    (a review id, a correction id, ...). This gathers the issue's own
    aggregate id plus every such id from tables that carry ``issue_id``
    directly, so that operator-attention and coordination heuristics
    below can scope ``events`` to "this issue's evidence" without
    guessing at payload contents.
    """

    ids = {issue_id}
    for table, column in (
        ("reviews", "review_id"),
        ("lead_corrections", "correction_id"),
        ("lead_assignments", "assignment_id"),
        ("residual_dispositions", "disposition_id"),
        ("merge_settlements", "settlement_id"),
        ("failed_launch_reseats", "reseat_id"),
    ):
        for row in _rows(
            database,
            f"SELECT {column} FROM {table} WHERE issue_id = ?",
            (issue_id,),
        ):
            ids.add(str(row[0]))
    return tuple(sorted(ids))


def _issue_cells_and_sessions(
    database: Database, issue_id: str
) -> tuple[frozenset[str], frozenset[str]]:
    """The set of ``cell_id``/``session_id`` values this issue's lead
    (and any subagent packets planned for it) ran under. Several
    launch/recovery tables (``managed_launches``, ``control_operations``,
    ``lead_children``, ``handoffs``) key on cell/session rather than
    issue, so this is the join back to "this issue" for them."""

    cells: set[str] = set()
    sessions: set[str] = set()
    for row in _rows(
        database,
        "SELECT cell_id, session_id FROM lead_assignments WHERE issue_id = ?",
        (issue_id,),
    ):
        cells.add(str(row["cell_id"]))
        sessions.add(str(row["session_id"]))
    for row in _rows(
        database,
        "SELECT cell_id, session_id FROM subagent_packets WHERE issue_id = ?",
        (issue_id,),
    ):
        cells.add(str(row["cell_id"]))
        sessions.add(str(row["session_id"]))
    for row in _rows(
        database,
        "SELECT incumbent_session_id, replacement_session_id, cell_id "
        "FROM failed_launch_reseats WHERE issue_id = ?",
        (issue_id,),
    ):
        sessions.add(str(row["incumbent_session_id"]))
        sessions.add(str(row["replacement_session_id"]))
        cells.add(str(row["cell_id"]))
    return frozenset(cells), frozenset(sessions)


# --------------------------------------------------------------------
# Compute attribution (Sol correction ffeb367f, C04)
# --------------------------------------------------------------------


def issue_sessions(
    database: Database, *, project_key: str, issue_id: str
) -> tuple[SessionRef, ...]:
    """Every root (lead) session that may have spent compute on this
    issue, in time order: ``lead_assignments`` (role ``"assignment"``),
    both sides of a ``failed_launch_reseats`` row (``"incumbent"``/
    ``"replacement"``), and any ``handoffs`` row for one of this
    issue's cells that names a ``replacement_session_id`` not already
    found (a rotation the ``lead_assignments``/reseat tables alone
    would not surface). ``work_claims`` contributes cell scope only --
    it carries no ``session_id`` of its own -- so a claimed cell with
    no assignment/reseat/handoff evidence yields no session, since
    there would be nothing to attribute a transcript to. Deduped on
    ``(cell_id, session_id)``: the first role a pair is discovered
    under (assignment, then incumbent/replacement, then handoff) is
    the one kept.
    """

    seen: dict[tuple[str, str], SessionRef] = {}
    ordered: list[tuple[str, SessionRef]] = []

    def _add(cell_id: str, session_id: str, role: str, at: object) -> None:
        key = (cell_id, session_id)
        if key in seen:
            return
        ref = SessionRef(cell_id=cell_id, session_id=session_id, role=role)  # type: ignore[arg-type]
        seen[key] = ref
        ordered.append((str(at) if at else "", ref))

    for row in _rows(
        database,
        "SELECT cell_id, session_id, created_at FROM lead_assignments "
        "WHERE project_key = ? AND issue_id = ? ORDER BY created_at",
        (project_key, issue_id),
    ):
        _add(
            str(row["cell_id"]),
            str(row["session_id"]),
            "assignment",
            row["created_at"],
        )

    for row in _rows(
        database,
        "SELECT cell_id, incumbent_session_id, replacement_session_id, "
        "created_at, transferred_at FROM failed_launch_reseats "
        "WHERE project_key = ? AND issue_id = ? ORDER BY created_at",
        (project_key, issue_id),
    ):
        cell_id = str(row["cell_id"])
        _add(cell_id, str(row["incumbent_session_id"]), "incumbent", row["created_at"])
        _add(
            cell_id,
            str(row["replacement_session_id"]),
            "replacement",
            row["transferred_at"] or row["created_at"],
        )

    cells = {ref.cell_id for ref in seen.values()}
    for row in _rows(
        database,
        "SELECT DISTINCT cell_id FROM work_claims "
        "WHERE project_key = ? AND issue_id = ?",
        (project_key, issue_id),
    ):
        cells.add(str(row["cell_id"]))

    if cells:
        clause, params = _in_clause(cells)
        for row in _rows(
            database,
            "SELECT cell_id, replacement_session_id, created_at FROM handoffs "
            f"WHERE cell_id IN {clause} AND replacement_session_id IS NOT NULL "
            "ORDER BY created_at",
            params,
        ):
            _add(
                str(row["cell_id"]),
                str(row["replacement_session_id"]),
                "replacement",
                row["created_at"],
            )

    ordered.sort(key=lambda item: item[0])
    return tuple(ref for _, ref in ordered)


def expected_descendants(database: Database, session_id: str) -> tuple[str, ...]:
    """Every ``lead_children.child_id`` ever started under
    ``session_id``, any state -- the full set of children a compute
    account must reconcile, not merely the ones a caller happened to
    supply a transcript for."""

    rows = _rows(
        database,
        "SELECT DISTINCT child_id FROM lead_children WHERE session_id = ?",
        (session_id,),
    )
    return tuple(sorted(str(row["child_id"]) for row in rows))


def _child_tool_use_ids(
    database: Database, *, session_id: str, child_id: str
) -> frozenset[str]:
    rows = _rows(
        database,
        "SELECT DISTINCT tool_use_id FROM lead_child_invocations "
        "WHERE session_id = ? AND child_id = ?",
        (session_id, child_id),
    )
    return frozenset(str(row["tool_use_id"]) for row in rows)


def _child_is_bound(
    database: Database, *, session_id: str, child_id: str, tool_use_id: str
) -> bool:
    """True when ``tool_use_id`` is this child's ONLY candidate AND no
    other child in the session also claims it -- the same BOUND
    definition ``residual_completion._child_invocation_binding`` uses
    (Sol correction 8e5d1413/6fab3b62): anything else is ambiguous and
    is never positively attributed."""

    shared = _rows(
        database,
        "SELECT 1 FROM lead_child_invocations WHERE session_id = ? "
        "AND tool_use_id = ? AND child_id != ? LIMIT 1",
        (session_id, tool_use_id, child_id),
    )
    return not shared


def attributed_descendants(
    database: Database, *, issue_id: str, session_id: str
) -> tuple[str, ...]:
    """Children of ``session_id`` positively attributed to
    ``issue_id`` through ``lead_child_invocations`` -> ``subagent_
    packets.issue_id`` -- the same BOUND (session_id, tool_use_id) pair
    join ``residual_completion._observe_children`` uses (see that
    function's docstring in the main branch's INFRA-322 code), except
    unrestricted by ``subagent_packets.state`` -- a historical baseline
    must reconcile children of ALREADY-TERMINAL packets too, not only
    the residual/nonterminal ones. An ambiguous or unbound child is
    never returned here -- see :func:`_child_is_bound`.
    """

    packet_rows = _rows(
        database,
        "SELECT DISTINCT tool_use_id FROM subagent_packets "
        "WHERE issue_id = ? AND session_id = ? AND tool_use_id IS NOT NULL",
        (issue_id, session_id),
    )
    issue_tool_use_ids = frozenset(str(row["tool_use_id"]) for row in packet_rows)
    if not issue_tool_use_ids:
        return ()

    attributed: list[str] = []
    for row in _rows(
        database,
        "SELECT DISTINCT child_id FROM lead_child_invocations WHERE session_id = ?",
        (session_id,),
    ):
        child_id = str(row["child_id"])
        candidates = _child_tool_use_ids(
            database, session_id=session_id, child_id=child_id
        )
        if len(candidates) != 1:
            continue
        (only_candidate,) = tuple(candidates)
        if only_candidate not in issue_tool_use_ids:
            continue
        if _child_is_bound(
            database,
            session_id=session_id,
            child_id=child_id,
            tool_use_id=only_candidate,
        ):
            attributed.append(child_id)
    return tuple(sorted(attributed))


def _session_issue_ids(database: Database, session_id: str) -> frozenset[str]:
    """Every issue this session has EVER served -- ``lead_assignments``,
    ``subagent_packets``, and both sides of ``failed_launch_reseats`` --
    used to tell a genuinely single-issue session (an otherwise-unbound
    child can still be safely attributed) from a multi-issue one (it
    cannot, and is reported ``"shared"`` instead)."""

    ids: set[str] = set()
    for row in _rows(
        database,
        "SELECT DISTINCT issue_id FROM lead_assignments WHERE session_id = ?",
        (session_id,),
    ):
        ids.add(str(row["issue_id"]))
    for row in _rows(
        database,
        "SELECT DISTINCT issue_id FROM subagent_packets WHERE session_id = ?",
        (session_id,),
    ):
        ids.add(str(row["issue_id"]))
    for row in _rows(
        database,
        "SELECT DISTINCT issue_id FROM failed_launch_reseats "
        "WHERE incumbent_session_id = ? OR replacement_session_id = ?",
        (session_id, session_id),
    ):
        ids.add(str(row["issue_id"]))
    return frozenset(ids)


def _classify_descendant(
    database: Database,
    *,
    issue_id: str,
    session_id: str,
    child_id: str,
    attributed_ids: frozenset[str],
) -> Attribution:
    if child_id in attributed_ids:
        return "attributed"
    candidates = _child_tool_use_ids(
        database, session_id=session_id, child_id=child_id
    )
    if len(candidates) == 1:
        (only_candidate,) = tuple(candidates)
        if _child_is_bound(
            database,
            session_id=session_id,
            child_id=child_id,
            tool_use_id=only_candidate,
        ):
            packet_row = database.execute(
                "SELECT issue_id FROM subagent_packets "
                "WHERE session_id = ? AND tool_use_id = ? LIMIT 1",
                (session_id, only_candidate),
            ).fetchone()
            if packet_row is not None and str(packet_row["issue_id"]) != issue_id:
                return "foreign"
    if len(_session_issue_ids(database, session_id)) > 1:
        return "shared"
    return "attributed"


def _build_compute(
    database: Database,
    *,
    project_key: str,
    issue_id: str,
    transcripts: Mapping[str, Path],
    child_transcripts: Mapping[str, Path],
) -> ComputeAccount:
    session_refs = issue_sessions(database, project_key=project_key, issue_id=issue_id)

    roots: list[RootAccount] = []
    supplied_roots = 0
    measured_roots = 0
    partial_roots = 0
    gaps: list[str] = []

    for ref in session_refs:
        path = transcripts.get(ref.session_id)
        if path is not None:
            supplied_roots += 1
            scan = scan_usage(path)
        else:
            scan = _empty_scan()
        # Sol correction e6af3889: a "partial" scan is real evidence of
        # a gap -- it never counts as cleanly "measured".
        if scan.status == "measured":
            measured_roots += 1
        else:
            if scan.status == "partial":
                partial_roots += 1
            gaps.append(
                f"root session {ref.session_id} (role={ref.role}) transcript "
                f"is {scan.status}"
            )
        if scan.status in ("missing", "unreadable", "unsupported"):
            attribution: Attribution = "missing"
        elif len(_session_issue_ids(database, ref.session_id)) > 1:
            attribution = "shared"
        else:
            attribution = "attributed"
        roots.append(
            RootAccount(
                session_id=ref.session_id,
                cell_id=ref.cell_id,
                role=ref.role,
                attribution=attribution,
                scan=scan,
            )
        )

    descendants: list[DescendantAccount] = []
    supplied_descendants = 0
    measured_descendants = 0
    partial_descendants = 0
    foreign_excluded = 0
    expected_descendant_total = 0

    for ref in session_refs:
        attributed_ids = frozenset(
            attributed_descendants(
                database, issue_id=issue_id, session_id=ref.session_id
            )
        )
        for child_id in expected_descendants(database, ref.session_id):
            attribution = _classify_descendant(
                database,
                issue_id=issue_id,
                session_id=ref.session_id,
                child_id=child_id,
                attributed_ids=attributed_ids,
            )
            path = child_transcripts.get(child_id)
            scan = scan_usage(path) if path is not None else _empty_scan()
            if attribution == "foreign":
                foreign_excluded += 1
                descendants.append(
                    DescendantAccount(child_id, ref.session_id, attribution, scan)
                )
                continue
            expected_descendant_total += 1
            if path is not None:
                supplied_descendants += 1
            if scan.status == "measured":
                measured_descendants += 1
            else:
                if scan.status == "partial":
                    partial_descendants += 1
                gaps.append(
                    f"descendant {child_id} (session={ref.session_id}, "
                    f"attribution={attribution}) transcript is {scan.status}"
                )
            descendants.append(
                DescendantAccount(child_id, ref.session_id, attribution, scan)
            )

    attributed_totals = _merge_usage(
        [root.scan.totals for root in roots if root.attribution == "attributed"]
        + [d.scan.totals for d in descendants if d.attribution == "attributed"]
    )
    shared_totals = _merge_usage(
        [root.scan.totals for root in roots if root.attribution == "shared"]
        + [d.scan.totals for d in descendants if d.attribution == "shared"]
    )

    expected_roots = len(session_refs)
    # Narrower flags (Sol correction e6af3889): the IMPLEMENTATION
    # transcripts alone, fully and cleanly measured -- none merely
    # "partial", missing, unreadable, or unsupported.
    implementation_roots_complete = (
        expected_roots > 0
        and supplied_roots == expected_roots
        and measured_roots == expected_roots
        and partial_roots == 0
    )
    descendants_complete = (
        supplied_descendants == expected_descendant_total
        and measured_descendants == expected_descendant_total
        and partial_descendants == 0
    )
    reviewer_control_roots: Literal["not_covered"] = "not_covered"
    # Aggregate completeness additionally requires reviewer/control-root
    # usage to be covered -- it never is with these transcripts, so
    # `complete` is False whenever reviewer_control_roots is
    # "not_covered", even when both narrower flags above are True.
    complete = (
        implementation_roots_complete
        and descendants_complete
        and reviewer_control_roots != "not_covered"
    )
    if expected_roots == 0:
        gaps.insert(
            0,
            "no issue-linked root sessions discovered (lead_assignments/"
            "failed_launch_reseats/handoffs/work_claims found none)",
        )
    gaps.append(
        "reviewer/control-root usage (Sol/Codex reviewer sessions and "
        "control-root turns) is not represented in these transcripts"
    )

    coverage = Coverage(
        expected_roots=expected_roots,
        supplied_roots=supplied_roots,
        measured_roots=measured_roots,
        partial_roots=partial_roots,
        expected_descendants=expected_descendant_total,
        supplied_descendants=supplied_descendants,
        measured_descendants=measured_descendants,
        partial_descendants=partial_descendants,
        foreign_descendants_excluded=foreign_excluded,
        implementation_roots_complete=implementation_roots_complete,
        descendants_complete=descendants_complete,
        reviewer_control_roots=reviewer_control_roots,
        complete=complete,
        gaps=tuple(gaps),
    )

    return ComputeAccount(
        roots=tuple(roots),
        descendants=tuple(descendants),
        attributed=attributed_totals,
        shared=shared_totals,
        coverage=coverage,
    )


def _build_delivery(database: Database, issue_id: str) -> DeliverySection:
    review_rows = _rows(
        database,
        "SELECT review_id, state, reviewed_sha, merge_sha, updated_at "
        "FROM reviews WHERE issue_id = ? ORDER BY created_at",
        (issue_id,),
    )
    candidates = {
        str(row["reviewed_sha"]) for row in review_rows if row["reviewed_sha"]
    }
    by_state: dict[str, int] = {}
    failed_reviews = 0
    merged_review_id: str | None = None
    merge_sha: str | None = None
    for row in review_rows:
        state = str(row["state"])
        by_state[state] = by_state.get(state, 0) + 1
        if state in _FAILED_REVIEW_STATES:
            failed_reviews += 1
        if state == "merged":
            merged_review_id = str(row["review_id"])
            merge_sha = row["merge_sha"]

    correction_rows = _rows(
        database,
        "SELECT packets_json FROM lead_corrections WHERE issue_id = ?",
        (issue_id,),
    )
    correction_packets = 0
    for row in correction_rows:
        try:
            packets = json.loads(row["packets_json"])
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(packets, list):
            correction_packets += len(packets)

    settlement_row = database.execute(
        "SELECT merge_sha, updated_at FROM merge_settlements "
        "WHERE issue_id = ? AND state = 'settled' "
        "ORDER BY updated_at DESC LIMIT 1",
        (issue_id,),
    ).fetchone()
    settled_at: str | None = None
    merged_and_settled = settlement_row is not None
    if settlement_row is not None:
        settled_at = settlement_row["updated_at"]
        merge_sha = merge_sha or settlement_row["merge_sha"]

    activated_generation: int | None = None
    if merge_sha:
        activation_row = database.execute(
            "SELECT generation FROM runtime_activations "
            "WHERE git_sha = ? ORDER BY activated_at DESC LIMIT 1",
            (merge_sha,),
        ).fetchone()
        if activation_row is not None:
            activated_generation = int(activation_row["generation"])

    admitted = bool(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE aggregate_type = 'issue' "
            "AND aggregate_id = ? AND event_type = 'issue.admitted'",
            (issue_id,),
        )
    )

    failed_packets = int(
        database.scalar(
            "SELECT COUNT(*) FROM subagent_packets WHERE issue_id = ? "
            "AND state IN ('failed', 'rejected')",
            (issue_id,),
        )
        or 0
    )

    return DeliverySection(
        candidates_submitted=len(candidates),
        reviews_by_state=tuple(sorted(by_state.items())),
        correction_rounds=len(correction_rows),
        correction_packets=correction_packets,
        merged_review_id=merged_review_id,
        merge_sha=merge_sha,
        settled_at=settled_at,
        activated_generation=activated_generation,
        admitted=admitted,
        completed=admitted and merged_and_settled,
        failed_or_abandoned_reviews=failed_reviews,
        failed_or_abandoned_packets=failed_packets,
    )


def _build_human(
    database: Database, issue_id: str, aggregate_ids: tuple[str, ...]
) -> HumanSection:
    operator_decisions = int(
        database.scalar(
            "SELECT COUNT(*) FROM operator_decisions WHERE issue_id = ?",
            (issue_id,),
        )
        or 0
    )

    operator_actor_events = 0
    coordination_seconds = 0.0
    if aggregate_ids:
        clause, params = _in_clause(aggregate_ids)
        tied_rows = _rows(
            database,
            "SELECT occurred_at, actor FROM events "
            f"WHERE aggregate_id IN {clause} ORDER BY sequence",
            params,
        )
        operator_actor_events = sum(
            1 for row in tied_rows if row["actor"] in _OPERATOR_ACTORS
        )
        for index, row in enumerate(tied_rows):
            if row["actor"] not in _OPERATOR_ACTORS:
                continue
            operator_at = _parse_ts(row["occurred_at"])
            if operator_at is None:
                continue
            for later in tied_rows[index + 1 :]:
                if later["actor"] in _OPERATOR_ACTORS:
                    continue
                next_at = _parse_ts(later["occurred_at"])
                if next_at is not None:
                    coordination_seconds += (next_at - operator_at).total_seconds()
                break

    hold_row = database.execute(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN released_at IS NOT NULL THEN 1 ELSE 0 END) AS released "
        "FROM assignment_replay_holds WHERE issue_id = ?",
        (issue_id,),
    ).fetchone()
    holds = int(hold_row["total"] or 0)
    releases = int(hold_row["released"] or 0)

    residual_dispositions = int(
        database.scalar(
            "SELECT COUNT(*) FROM residual_dispositions WHERE issue_id = ?",
            (issue_id,),
        )
        or 0
    )

    return HumanSection(
        operator_decisions=operator_decisions,
        operator_actor_events=operator_actor_events,
        assignment_replay_holds=holds,
        assignment_replay_releases=releases,
        residual_dispositions=residual_dispositions,
        coordination_seconds=coordination_seconds,
    )


def _rotation_outcomes(
    database: Database, handoff_ids: tuple[str, ...]
) -> tuple[int, float, int]:
    """Read ``lead_rotation.py``'s own durable event ledger for genuine
    rotation OUTCOMES on these handoffs -- never ``rotation_queue``
    occupancy, which ``_journal_completed`` deletes the instant a
    rotation completes and therefore never holds historical cost (Sol
    correction ffeb367f, C05). Each ``lead_rotation.completed`` whose
    payload ``outcome`` is ``"complete"`` (a genuine transfer, not an
    early-claim ``"blocked"`` close) is paired with the newest
    still-open ``lead_rotation.attempt``/``lead_rotation.takeover`` on
    that SAME handoff -- its own owning ledger link, never "the next
    arbitrary tied event". Returns
    ``(rotations_completed, rotation_seconds_known, pairs_incomplete)``;
    a completion with no open attempt to pair (should not happen, but
    fails safe) counts toward ``pairs_incomplete`` instead of
    fabricating a duration.
    """

    if not handoff_ids:
        return 0, 0.0, 0
    clause, params = _in_clause(handoff_ids)
    event_types = (*_ROTATION_OPEN_EVENT_TYPES, _ROTATION_COMPLETED_EVENT_TYPE)
    type_clause, type_params = _in_clause(event_types)
    rows = _rows(
        database,
        "SELECT aggregate_id AS handoff_id, event_type, occurred_at, "
        "payload_json FROM events WHERE aggregate_type = 'handoff' "
        f"AND aggregate_id IN {clause} AND event_type IN {type_clause} "
        "ORDER BY sequence",
        (*params, *type_params),
    )
    completed = 0
    seconds_known = 0.0
    pairs_incomplete = 0
    open_start: dict[str, str] = {}
    for row in rows:
        handoff_id = str(row["handoff_id"])
        event_type = str(row["event_type"])
        occurred_at = str(row["occurred_at"])
        if event_type in _ROTATION_OPEN_EVENT_TYPES:
            open_start[handoff_id] = occurred_at
            continue
        try:
            payload = json.loads(row["payload_json"])
        except (json.JSONDecodeError, TypeError):
            payload = {}
        outcome = payload.get("outcome") if isinstance(payload, dict) else None
        start_at = open_start.pop(handoff_id, None)
        if outcome != "complete":
            continue
        completed += 1
        start = _parse_ts(start_at) if start_at else None
        end = _parse_ts(occurred_at)
        if start is not None and end is not None:
            seconds_known += (end - start).total_seconds()
        else:
            pairs_incomplete += 1
    return completed, seconds_known, pairs_incomplete


def _build_launches(
    database: Database,
    cells: frozenset[str],
    sessions: frozenset[str],
    issue_id: str,
    window: tuple[str | None, str | None],
) -> LaunchesSection:
    failed_reseats = int(
        database.scalar(
            "SELECT COUNT(*) FROM failed_launch_reseats WHERE issue_id = ?",
            (issue_id,),
        )
        or 0
    )

    managed = 0
    duplicates = 0
    if cells or sessions:
        cell_clause, cell_params = _in_clause(cells) if cells else ("()", ())
        session_clause, session_params = (
            _in_clause(sessions) if sessions else ("()", ())
        )
        conditions = []
        params: list[str] = []
        if cells:
            conditions.append(f"cell_id IN {cell_clause}")
            params.extend(cell_params)
        if sessions:
            conditions.append(f"session_id IN {session_clause}")
            params.extend(session_params)
        where = " OR ".join(conditions)
        first_at, last_at = window
        sql = (
            "SELECT cell_id, generation, launched_at FROM managed_launches "
            f"WHERE ({where})"
        )
        if first_at is not None and last_at is not None:
            sql += " AND launched_at BETWEEN ? AND ?"
            params.extend([first_at, last_at])
        rows = _rows(database, sql, tuple(params))
        managed = len(rows)
        by_cell_generation: dict[tuple[str, int], int] = {}
        for row in rows:
            key = (str(row["cell_id"]), int(row["generation"]))
            by_cell_generation[key] = by_cell_generation.get(key, 0) + 1
        duplicates = sum(1 for count in by_cell_generation.values() if count > 1)

    handoffs = 0
    rotations_completed = 0
    rotations_pending = 0
    rotation_seconds = 0.0
    rotation_pairs_incomplete = 0
    if cells:
        clause, params = _in_clause(cells)
        first_at, last_at = window
        sql = f"SELECT COUNT(*) FROM handoffs WHERE cell_id IN {clause}"
        handoff_params = list(params)
        if first_at is not None and last_at is not None:
            sql += " AND created_at BETWEEN ? AND ?"
            handoff_params.extend([first_at, last_at])
        handoffs = int(database.scalar(sql, tuple(handoff_params)) or 0)

        handoff_id_rows = _rows(
            database,
            f"SELECT handoff_id FROM handoffs WHERE cell_id IN {clause}",
            params,
        )
        handoff_ids = tuple(str(row["handoff_id"]) for row in handoff_id_rows)
        rotations_completed, rotation_seconds, rotation_pairs_incomplete = (
            _rotation_outcomes(database, handoff_ids)
        )
        rotations_pending = int(
            database.scalar(
                f"SELECT COUNT(*) FROM rotation_queue WHERE cell_id IN {clause}",
                params,
            )
            or 0
        )

    return LaunchesSection(
        managed_launches=managed,
        failed_launch_reseats=failed_reseats,
        handoffs=handoffs,
        rotations_completed=rotations_completed,
        rotations_pending=rotations_pending,
        rotation_seconds=rotation_seconds,
        rotation_pairs_incomplete=rotation_pairs_incomplete,
        duplicate_launch_indicators=duplicates,
    )


def _json_identity(raw: object) -> tuple[str | None, str | None, str | None]:
    """Best-effort extraction of an ``issue_id``/``cell_id``/
    ``session_id`` field from one JSON-encoded ledger column (Sol
    correction e6af3889, packet 4). Returns ``(None, None, None)`` for
    anything that is not a JSON object, or one naming none of these
    fields -- ``stalls.py``'s own ``predicate_json``/``proposed_json``/
    ``remedy_json``/``detail`` never do today (a stall predicate
    carries only a normalized reason/signal), but a TEXT column can
    hold whichever shape the ledger evolves to support, and a caller
    (or a test standing in for one) may already write one."""

    if not isinstance(raw, str) or not raw:
        return None, None, None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None, None, None
    if not isinstance(data, dict):
        return None, None, None

    def _str_field(key: str) -> str | None:
        value = data.get(key)
        return value if isinstance(value, str) and value else None

    return _str_field("issue_id"), _str_field("cell_id"), _str_field("session_id")


def _merge_identity(
    *candidates: tuple[str | None, str | None, str | None],
) -> tuple[str | None, str | None, str | None]:
    """First non-``None`` value per field, across several
    :func:`_json_identity` results for the same row (e.g. its
    ``predicate_json`` and ``proposed_json`` and ``remedy_json``)."""

    issue_id = cell_id = session_id = None
    for found_issue, found_cell, found_session in candidates:
        issue_id = issue_id or found_issue
        cell_id = cell_id or found_cell
        session_id = session_id or found_session
    return issue_id, cell_id, session_id


StallOwner = Literal["own", "foreign", "unattributed"]


def _classify_stall_owner(
    identity: tuple[str | None, str | None, str | None],
    *,
    issue_id: str,
    cells: frozenset[str],
    sessions: frozenset[str],
) -> StallOwner:
    """Positive identity ONLY (Sol correction e6af3889, packet 4): a
    named ``issue_id`` is authoritative (match is ``"own"``, mismatch
    is ``"foreign"``); absent that, a named ``session_id`` or
    ``cell_id`` is checked against this issue's OWN set. A row naming
    none of these carries no resolvable owner at all --
    ``"unattributed"``, never silently folded into this issue's own
    recovery accounting just because it fell inside the issue's
    wall-clock window."""

    found_issue, found_cell, found_session = identity
    if found_issue is not None:
        return "own" if found_issue == issue_id else "foreign"
    if found_session is not None:
        return "own" if found_session in sessions else "foreign"
    if found_cell is not None:
        return "own" if found_cell in cells else "foreign"
    return "unattributed"


def _stall_recovery_intervals(
    database: Database,
    *,
    project_key: str,
    issue_id: str,
    cells: frozenset[str],
    sessions: frozenset[str],
    window: tuple[str | None, str | None],
) -> tuple[int, int, tuple[RecoveryInterval, ...], tuple[RecoveryInterval, ...]]:
    """Stall consultations and their remedy executions for the project
    in the window, paired ONLY through their own owning ledger
    identity for the INTERVAL boundaries (a consultation's ``asked_at``
    -> ``resolved_at``, a remedy execution's single ``executed_at``)
    and attributed to ``issue_id`` ONLY through positive ledger
    OWNERSHIP identity (Sol correction e6af3889, packet 4, correcting
    ffeb367f/C05 again): the previous slice selected every project
    consultation/execution inside the issue's wall-clock window with
    no ownership check at all, so overlapping same-project issues
    received the SAME consultation/remedy durations, and a remedy with
    only ``executed_at`` was reported ``seconds=0.0, complete=True`` --
    an outcome timestamp does not prove the remedy took zero time.

    A row's ownership is resolved from :func:`_json_identity` over its
    ``predicate_json``/``proposed_json``/``remedy_json`` (consultations)
    or ``detail`` (executions); see :func:`_classify_stall_owner`. A
    row classified ``"foreign"`` (positively identified as ANOTHER
    issue's) is excluded entirely -- never counted or reported here. A
    row classified ``"unattributed"`` (no identity field at all -- in
    practice EVERY row today, since ``stalls.py`` writes none) is
    returned separately for the caller to report under
    ``RecoverySection.unattributed_recovery``, never mixed into this
    issue's own ``recovery_intervals``.

    A consultation with no ``resolved_at`` yet is ``seconds=None,
    complete=False`` rather than zero. Remedy executions are scoped to
    exactly the predicate keys ANY consultation in this window named
    (their own durable link, not every execution ever recorded for
    that predicate) and are always ``seconds=None, complete=False`` --
    a single ``executed_at`` instant is a real, countable outcome, but
    never an invented duration.

    Returns ``(stall_consultations, stall_remedies, recovery_intervals,
    unattributed_intervals)`` where the first three are scoped to rows
    classified ``"own"``.
    """

    first_at, last_at = window
    if first_at is None or last_at is None:
        return 0, 0, (), ()

    consultation_rows = _rows(
        database,
        "SELECT consultation_id, predicate_key, predicate_json, "
        "proposed_json, remedy_json, asked_at, resolved_at "
        "FROM stall_consultations WHERE project_key = ? "
        "AND asked_at BETWEEN ? AND ? ORDER BY asked_at",
        (project_key, first_at, last_at),
    )
    own_intervals: list[RecoveryInterval] = []
    unattributed_intervals: list[RecoveryInterval] = []
    predicate_keys: set[str] = set()
    own_consultations = 0

    for row in consultation_rows:
        predicate_keys.add(str(row["predicate_key"]))
        identity = _merge_identity(
            _json_identity(row["predicate_json"]),
            _json_identity(row["proposed_json"]),
            _json_identity(row["remedy_json"]),
        )
        owner = _classify_stall_owner(
            identity, issue_id=issue_id, cells=cells, sessions=sessions
        )
        if owner == "foreign":
            continue
        asked_at = row["asked_at"]
        resolved_at = row["resolved_at"]
        seconds: float | None = None
        complete = False
        if resolved_at:
            start = _parse_ts(asked_at)
            end = _parse_ts(resolved_at)
            if start is not None and end is not None:
                seconds = (end - start).total_seconds()
                complete = True
        interval = RecoveryInterval(
            kind="stall_consultation",
            owner_id=str(row["consultation_id"]),
            started_at=asked_at,
            ended_at=resolved_at,
            seconds=seconds,
            complete=complete,
        )
        if owner == "own":
            own_consultations += 1
            own_intervals.append(interval)
        else:
            unattributed_intervals.append(interval)

    execution_rows: list[Any] = []
    if predicate_keys:
        clause, params = _in_clause(predicate_keys)
        execution_rows = _rows(
            database,
            "SELECT execution_id, executed_at, detail FROM stall_executions "
            f"WHERE predicate_key IN {clause} AND executed_at BETWEEN ? AND ?",
            (*params, first_at, last_at),
        )
    own_remedies = 0
    for row in execution_rows:
        executed_at = str(row["executed_at"])
        owner = _classify_stall_owner(
            _json_identity(row["detail"]),
            issue_id=issue_id,
            cells=cells,
            sessions=sessions,
        )
        if owner == "foreign":
            continue
        # A remedy execution's ledger records one instant, not a span:
        # it IS a real, countable outcome, but that single instant does
        # not prove the remedy took zero time (Sol correction e6af3889,
        # packet 4) -- never an invented elapsed value.
        interval = RecoveryInterval(
            kind="stall_remedy",
            owner_id=str(row["execution_id"]),
            started_at=executed_at,
            ended_at=None,
            seconds=None,
            complete=False,
        )
        if owner == "own":
            own_remedies += 1
            own_intervals.append(interval)
        else:
            unattributed_intervals.append(interval)

    return (
        own_consultations,
        own_remedies,
        tuple(own_intervals),
        tuple(unattributed_intervals),
    )


def _build_recovery(
    database: Database,
    issue_id: str,
    project_key: str,
    cells: frozenset[str],
    sessions: frozenset[str],
    window: tuple[str | None, str | None],
) -> RecoverySection:
    wake_row = database.execute(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN reset_at IS NOT NULL THEN 1 ELSE 0 END) AS resets "
        "FROM lead_terminal_wakes WHERE issue_id = ?",
        (issue_id,),
    ).fetchone()
    terminal_wakes = int(wake_row["total"] or 0)
    terminal_resets = int(wake_row["resets"] or 0)

    wake_delivery_redeliveries = int(
        database.scalar(
            "SELECT COALESCE(SUM(MAX(attempts - 1, 0)), 0) "
            "FROM wake_deliveries WHERE issue_id = ?",
            (issue_id,),
        )
        or 0
    )

    actionable = non_actionable = 0
    by_kind: dict[str, int] = {}
    if sessions:
        clause, params = _in_clause(sessions)
        first_at, last_at = window
        sql = (
            "SELECT kind, result_json FROM control_operations "
            f"WHERE session_id IN {clause}"
        )
        control_params = list(params)
        if first_at is not None and last_at is not None:
            sql += " AND created_at BETWEEN ? AND ?"
            control_params.extend([first_at, last_at])
        sql += " ORDER BY kind"
        for row in _rows(database, sql, tuple(control_params)):
            kind = str(row["kind"])
            by_kind[kind] = by_kind.get(kind, 0) + 1
            if _control_operation_actionable(kind, row["result_json"]):
                actionable += 1
            else:
                non_actionable += 1

    stall_consultations, stall_remedies, recovery_intervals, unattributed_intervals = (
        _stall_recovery_intervals(
            database,
            project_key=project_key,
            issue_id=issue_id,
            cells=cells,
            sessions=sessions,
            window=window,
        )
    )
    recovery_seconds_known = sum(
        interval.seconds for interval in recovery_intervals if interval.complete
    )
    recovery_intervals_incomplete = sum(
        1 for interval in recovery_intervals if not interval.complete
    )

    return RecoverySection(
        terminal_wakes=terminal_wakes,
        terminal_wake_redeliveries=terminal_resets,
        wake_delivery_redeliveries=wake_delivery_redeliveries,
        control_operations_actionable=actionable,
        control_operations_non_actionable=non_actionable,
        control_operations_by_kind=tuple(sorted(by_kind.items())),
        stall_consultations=stall_consultations,
        stall_remedies=stall_remedies,
        recovery_intervals=recovery_intervals,
        recovery_seconds_known=recovery_seconds_known,
        recovery_intervals_incomplete=recovery_intervals_incomplete,
        unattributed_recovery=UnattributedRecovery(
            count=len(unattributed_intervals), intervals=unattributed_intervals
        ),
    )


def _build_verification(
    database: Database, issue_id: str, window: tuple[str | None, str | None]
) -> VerificationSection:
    first_at, last_at = window
    unattributed_receipts = 0
    unattributed_duration = 0.0
    repeated = 0
    if first_at is not None and last_at is not None:
        rows = _rows(
            database,
            "SELECT command, duration_seconds FROM verification_receipts "
            "WHERE created_at BETWEEN ? AND ?",
            (first_at, last_at),
        )
        unattributed_receipts = len(rows)
        unattributed_duration = sum(float(row["duration_seconds"]) for row in rows)
        command_counts: dict[str, int] = {}
        for row in rows:
            command = str(row["command"])
            command_counts[command] = command_counts.get(command, 0) + 1
        repeated = sum(count - 1 for count in command_counts.values() if count > 1)

    packet_rows = _rows(
        database,
        "SELECT model_tier, effort, state, COUNT(*) AS n FROM subagent_packets "
        "WHERE issue_id = ? GROUP BY model_tier, effort, state",
        (issue_id,),
    )
    packets_by = tuple(
        sorted(
            (
                str(row["model_tier"]),
                str(row["effort"]),
                str(row["state"]),
                int(row["n"]),
            )
            for row in packet_rows
        )
    )

    return VerificationSection(
        unattributed_receipts=unattributed_receipts,
        unattributed_duration_seconds=unattributed_duration,
        repeated_verification=repeated,
        packets_by_tier_effort_state=packets_by,
    )


def _build_wall(database: Database, issue_id: str) -> WallSection:
    row = database.execute(
        "SELECT MIN(occurred_at) AS first_at, MAX(occurred_at) AS last_at "
        "FROM events WHERE aggregate_type = 'issue' AND aggregate_id = ?",
        (issue_id,),
    ).fetchone()
    first_at = row["first_at"] if row else None
    last_at = row["last_at"] if row else None
    elapsed: float | None = None
    start = _parse_ts(first_at)
    end = _parse_ts(last_at)
    if start is not None and end is not None:
        elapsed = (end - start).total_seconds()
    return WallSection(first_at=first_at, last_at=last_at, elapsed_seconds=elapsed)


def _build_host(
    database: Database, window: tuple[str | None, str | None]
) -> HostSection:
    first_at, last_at = window
    if first_at is None or last_at is None:
        return HostSection(0, None, None, None)

    rows = _rows(
        database,
        "SELECT pressure, available_memory_bytes, managed_rss_bytes "
        "FROM resource_samples WHERE sampled_at BETWEEN ? AND ?",
        (first_at, last_at),
    )
    if not rows:
        return HostSection(0, None, None, None)

    max_pressure: str | None = None
    max_rank = -1
    min_available: int | None = None
    max_rss: int | None = None
    for row in rows:
        pressure = str(row["pressure"])
        rank = _PRESSURE_ORDER.get(pressure, -1)
        if rank > max_rank:
            max_rank = rank
            max_pressure = pressure
        available = int(row["available_memory_bytes"])
        min_available = available if min_available is None else min(
            min_available, available
        )
        rss = int(row["managed_rss_bytes"])
        max_rss = rss if max_rss is None else max(max_rss, rss)

    return HostSection(
        samples=len(rows),
        max_pressure=max_pressure,
        min_available_memory_bytes=min_available,
        max_managed_rss_bytes=max_rss,
    )


def build_scorecard(
    database: Database,
    *,
    project_key: str,
    issue_id: str,
    transcripts: Mapping[str, Path] = _EMPTY_TRANSCRIPTS,
    child_transcripts: Mapping[str, Path] = _EMPTY_TRANSCRIPTS,
    now: datetime | None = None,
) -> Scorecard:
    """Build the INFRA-305 baseline scorecard for one issue.

    Read-only: no table is written and no transcript is written. Every
    section degrades to zero/``None`` counters when its evidence is
    absent -- see the module docstring and each ``_build_*`` helper for
    the exact table(s) and heuristic each section uses. ``notes``
    records anything a reader should know about how a section was
    scoped. ``transcripts`` maps ``session_id`` -> lead transcript path
    for every root :func:`issue_sessions` discovers (a session with no
    entry is reported ``missing``, not silently zero-cost);
    ``child_transcripts`` maps ``child_id`` -> path for every
    descendant :func:`expected_descendants` discovers. See
    :class:`ComputeAccount`/:class:`Coverage` for how compute is
    reconciled against that expected evidence.
    """

    moment = now or datetime.now(UTC)
    notes: list[str] = []

    wall = _build_wall(database, issue_id)
    window = (wall.first_at, wall.last_at)
    if wall.first_at is None:
        notes.append(
            "no aggregate_type='issue' events found for this issue; wall, "
            "verification, and host sections have no time window and "
            "report zero rather than guess at one"
        )

    aggregate_ids = _issue_aggregate_ids(database, issue_id)
    cells, sessions = _issue_cells_and_sessions(database, issue_id)
    if not cells and not sessions:
        notes.append(
            "no lead_assignments/subagent_packets/failed_launch_reseats rows "
            "found for this issue; launches and recovery control-operation "
            "counters have no cell/session scope and report zero"
        )

    delivery = _build_delivery(database, issue_id)
    human = _build_human(database, issue_id, aggregate_ids)
    launches = _build_launches(database, cells, sessions, issue_id, window)
    recovery = _build_recovery(
        database, issue_id, project_key, cells, sessions, window
    )
    verification = _build_verification(database, issue_id, window)
    notes.append(
        "verification_receipts carries no issue/candidate join in this "
        "schema (gate_id/tree_hash only); every window-scoped receipt is "
        "reported under verification.unattributed_* and never counted as "
        "this issue's own cost"
    )

    compute = _build_compute(
        database,
        project_key=project_key,
        issue_id=issue_id,
        transcripts=transcripts,
        child_transcripts=child_transcripts,
    )
    if not compute.coverage.complete:
        if (
            compute.coverage.implementation_roots_complete
            and compute.coverage.descendants_complete
        ):
            notes.append(
                "compute coverage: all implementation transcripts are "
                "fully measured (implementation_roots_complete, "
                "descendants_complete) but reviewer/control-root usage "
                "is not represented in these transcripts, so aggregate "
                "compute.coverage.complete is False -- see "
                "compute.coverage.gaps"
            )
        else:
            notes.append(
                "compute coverage is incomplete -- see compute.coverage.gaps"
            )

    host = _build_host(database, window)

    return Scorecard(
        project_key=project_key,
        issue_id=issue_id,
        generated_at=moment.isoformat(),
        delivery=delivery,
        human=human,
        launches=launches,
        recovery=recovery,
        verification=verification,
        compute=compute,
        wall=wall,
        host=host,
        notes=tuple(notes),
    )
