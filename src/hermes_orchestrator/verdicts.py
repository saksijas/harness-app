"""Strict structured review verdicts and correction packets.

INFRA-217: ``pr_number`` is retired as reviewer-supplied authority. The
reviewer's document asserts only ``verdict``/``repository``/``branch``/
``reviewed_sha``/``packets`` (and each packet's own
severity/repository/branch/reviewed_sha/evidence/etc); PR and merge
identity are discovered from GitHub by repository, branch, and reviewed
head SHA elsewhere (``merger_turns.MergerTurnService``), never trusted
from or vacuously matched against the document under validation.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from typing import Any, Literal

VERDICTS = ("approved", "corrections_required")
SEVERITIES = ("Critical", "Important")

#: INFRA-200: the canonical reviewer-fix labels, each mapped to the
#: durable value already recorded in state. Accepted by
#: :func:`normalize_verdict` in addition to the durable values
#: themselves (which normalize to themselves) — ``ACCEPT`` and
#: ``ACCEPT_WITH_REVIEWER_FIX`` both settle as an ``approved`` durable
#: verdict, and ``REWORK_REQUIRED`` settles as ``corrections_required``.
#: :func:`parse_verdict` calls :func:`normalize_verdict` on the
#: document's own ``verdict`` field, so a Sol verdict carrying one of
#: these three labels parses exactly as its durable value — no schema
#: change: no jsonschema (or other) validator in this codebase
#: enforces ``schemas/review-verdict.json``'s narrower two-value enum
#: against an inbound document before it reaches ``parse_verdict``;
#: that file is read only by
#: ``test_schema_files_mirror_the_typed_contract``, which asserts on
#: its own content and stays unmodified and green.
VERDICT_LABELS: dict[str, str] = {
    "ACCEPT": "approved",
    "ACCEPT_WITH_REVIEWER_FIX": "approved",
    "REWORK_REQUIRED": "corrections_required",
}

# The exact human-readable terminal/idle turn report. It still completes the
# turn and leaves no active goal continuation; only a validated queue wake may
# reactivate the Merger.
IDLE_TERMINAL_REPORT = "Review queue empty — waiting for the next assignment."
#: INFRA-215 controls plan Task 2 (Task 0.5): migration compatibility only.
#: A Merger thread provisioned under the previous generation's durable
#: goal still reports this exact legacy terminal token on an empty
#: queue; it is treated as idle (no verdict) alongside
#: :data:`IDLE_TERMINAL_REPORT` so those threads keep working across the
#: rename, with no new persisted state and no free-text matching beyond
#: the exact token.
LEGACY_IDLE_TERMINAL_REPORTS = frozenset({"BLOCKED_ON_EXTERNAL_INTAKE"})
_FORBIDDEN_PAUSE_REPORT = "PAUSED_NO_ELIGIBLE_WORK"
_ENVELOPE_KEYS = frozenset(
    {
        "verdict",
        "repository",
        "branch",
        "reviewed_sha",
        "packets",
    }
)
#: INFRA-340 Sol correction e64b01cc: the ONE optional envelope key a
#: ``corrections_required`` document may additionally carry -- a typed,
#: closed-vocabulary signal that this specific return is administrative
#: (the candidate itself needed no code change; a repairable external
#: condition blocked settlement) rather than substantive. Never inferred
#: from free text: a document either carries this exact key with one of
#: :data:`ADMINISTRATIVE_CONDITIONS`'s values, or the review is
#: substantive and terminal.
_OPTIONAL_ENVELOPE_KEYS = frozenset({"administrative_condition"})
#: The closed vocabulary :func:`parse_verdict` accepts for
#: ``administrative_condition``. Adding a new condition means adding it
#: here (and to the ``Literal`` on :class:`ReviewVerdict`) -- never
#: widening this to arbitrary reviewer text.
ADMINISTRATIVE_CONDITIONS = ("missing_pull_request",)
#: The fixed, code-owned prefix a corrections_required ``reviews`` row's
#: ``reason`` column carries when it records a typed administrative
#: condition (see ``reviews.ReviewService.record_verdict_in``). A caller
#: reading this back (``codex_merger.CodexMerger.register_wake``) does
#: an EXACT whole-value match against this prefix plus one of
#: :data:`ADMINISTRATIVE_CONDITIONS` -- never a substring search or any
#: other inference over reviewer-authored text.
ADMINISTRATIVE_CONDITION_REASON_PREFIX = "administrative_condition:"
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
#: The exact reviewer-supplied key set of one correction packet. Public
#: because the durable outbox derives its own stored-packet key set from
#: this one (plus the stamped ``pr_number``), so the two cannot drift.
PACKET_KEYS = frozenset(
    {
        "severity",
        "repository",
        "branch",
        "reviewed_sha",
        "evidence",
        "acceptance_criterion",
        "required_correction",
        "required_tests",
    }
)
#: INFRA-623: the one optional reviewer-supplied packet key -- a plain
#: paragraph for product readers; the other fields are its technical
#: detail. Absent on every pre-existing packet, which still loads.
PACKET_OPTIONAL_KEYS = frozenset({"summary_plain"})
#: The packet fields that must each be a non-empty string.
_PACKET_TEXT_KEYS = (
    "repository",
    "branch",
    "evidence",
    "acceptance_criterion",
    "required_correction",
)


class VerdictError(ValueError):
    """Raised for any structured verdict that violates the schema."""


def normalize_verdict(value: str) -> tuple[str, dict[str, Any]]:
    """Normalize one verdict spelling to its durable value (INFRA-200).

    Accepts both the durable values already recorded in state
    (``approved``, ``corrections_required``) and the three canonical
    reviewer-facing labels in :data:`VERDICT_LABELS` — ``ACCEPT``,
    ``ACCEPT_WITH_REVIEWER_FIX``, and ``REWORK_REQUIRED``. Anything
    else raises :class:`VerdictError`.

    Returns the durable value paired with the marker fields a caller
    merges into a stored ``verdict_json`` payload. No schema change is
    needed to retain the original spelling: it always rides along
    under ``label`` in that returned dict, and
    ``ACCEPT_WITH_REVIEWER_FIX`` additionally carries ``reviewer_fix:
    True`` so a reviewer-fix-eligible approval stays distinguishable
    after normalization collapses it to ``approved``. Every read path
    that only inspects the durable value (the first tuple element)
    keeps working unchanged.
    """

    if value in VERDICTS:
        durable = value
    elif value in VERDICT_LABELS:
        durable = VERDICT_LABELS[value]
    else:
        raise VerdictError(f"unknown verdict {value!r}")
    marker: dict[str, Any] = {"label": value}
    if value == "ACCEPT_WITH_REVIEWER_FIX":
        marker["reviewer_fix"] = True
    return durable, marker


def administrative_condition_reason(condition: str) -> str:
    """The exact ``reviews.reason`` value that records ``condition``.

    Raises :class:`VerdictError` for anything outside
    :data:`ADMINISTRATIVE_CONDITIONS` -- the reason column never carries
    a fabricated or free-form administrative marker.
    """

    if condition not in ADMINISTRATIVE_CONDITIONS:
        raise VerdictError(f"unknown administrative condition {condition!r}")
    return f"{ADMINISTRATIVE_CONDITION_REASON_PREFIX}{condition}"


def parse_administrative_condition_reason(reason: str | None) -> str | None:
    """The typed administrative condition durably encoded in one
    review's ``reason`` column, or ``None``.

    This is the ONLY place a review's ``reason`` text is ever read back
    as this typed signal, and it never parses free text: ``reason``
    must be an EXACT match of :func:`administrative_condition_reason`
    for one of :data:`ADMINISTRATIVE_CONDITIONS` -- any other reason
    (``None``, a substantive correction's reason, or unrelated status
    text) returns ``None``.
    """

    if reason is None or not reason.startswith(
        ADMINISTRATIVE_CONDITION_REASON_PREFIX
    ):
        return None
    condition = reason[len(ADMINISTRATIVE_CONDITION_REASON_PREFIX):]
    return condition if condition in ADMINISTRATIVE_CONDITIONS else None


@dataclass(frozen=True, slots=True)
class CorrectionPacket:
    """One structured Critical or Important finding returned to the lead."""

    severity: str
    repository: str
    branch: str
    #: INFRA-217: not reviewer-supplied — parsed packets carry ``0``
    #: until :meth:`ReviewVerdict.with_pr_number` stamps the
    #: GitHub-derived number; internal producers (CI window) stamp
    #: their own known number directly.
    pr_number: int
    reviewed_sha: str
    evidence: str
    acceptance_criterion: str
    required_correction: str
    required_tests: tuple[str, ...]
    #: INFRA-384 S2: set only on one root-cause group's packet inside a
    #: multi-group CI failure correction (``ci_failure_groups``); its
    #: rework packet is ``rework:<correction_id>:<group_key>``. Never
    #: reviewer-supplied, and absent from every other packet's stored form.
    group_key: str | None = None
    #: INFRA-384 S2: the group's reproduction command, beside ``group_key``.
    reproduction: str | None = None
    #: INFRA-623: optional plain-language paragraph for product readers.
    summary_plain: str | None = None


@dataclass(frozen=True, slots=True)
class VerdictBinding:
    """The admitted candidate identity every verdict must bind exactly."""

    repository: str
    branch: str
    reviewed_sha: str


@dataclass(frozen=True, slots=True)
class ReviewVerdict:
    """The Merger's structured outcome for one reviewed candidate."""

    verdict: str
    repository: str
    branch: str
    #: INFRA-217: never read from the document — ``0`` at parse until
    #: :meth:`with_pr_number` stamps the GitHub-derived number.
    pr_number: int
    reviewed_sha: str
    packets: tuple[CorrectionPacket, ...]
    #: INFRA-340 Sol correction e64b01cc: set ONLY when the reviewer's
    #: document carried the optional typed ``administrative_condition``
    #: envelope key (never inferred from free text). ``None`` for every
    #: ``approved`` verdict and for a ``corrections_required`` verdict
    #: whose return is substantive -- both are terminal for same-SHA
    #: recovery purposes; see ``codex_merger.CodexMerger.register_wake``.
    administrative_condition: Literal["missing_pull_request"] | None = None
    #: INFRA-200: the exact JSON text of the parsed envelope with
    #: ``verdict`` normalized to the durable value and
    #: :func:`normalize_verdict`'s marker (``label``, and
    #: ``reviewer_fix: true`` for ACCEPT_WITH_REVIEWER_FIX) merged in —
    #: the payload a caller persists into
    #: ``submitted_verdicts.verdict_json`` to retain the original
    #: reviewer-facing label alongside the durable value. Empty for a
    #: ``ReviewVerdict`` built outside :func:`parse_verdict` (no
    #: schema change: this rides inside the existing JSON blob, not a
    #: new column).
    verdict_json: str = ""

    def with_pr_number(self, pr_number: int) -> ReviewVerdict:
        """Stamp the GitHub-derived pull request number, envelope and
        packets alike, returning the bound copy (INFRA-217)."""

        return ReviewVerdict(
            verdict=self.verdict,
            repository=self.repository,
            branch=self.branch,
            pr_number=pr_number,
            reviewed_sha=self.reviewed_sha,
            packets=tuple(
                replace(packet, pr_number=pr_number)
                for packet in self.packets
            ),
            administrative_condition=self.administrative_condition,
            verdict_json=self.verdict_json,
        )

    @classmethod
    def from_wire(
        cls, text: str, *, expected: VerdictBinding
    ) -> ReviewVerdict:
        """Parse ONE structured verdict document off the wire.

        INFRA-283 slice D: this is the single place a reviewer's (or an
        operator's) raw verdict text is ever turned into a
        :class:`ReviewVerdict` — the stable internal form every caller
        downstream of a fresh submission reads instead of re-deriving its
        own ad hoc parse of the same JSON. See :func:`parse_verdict`
        (kept as a thin, behavior-identical alias so every existing
        caller and test keeps working unchanged) for the full contract:
        stale-or-foreign rejection, the INFRA-217 retired ``pr_number``
        check, INFRA-200 label normalization, and the INFRA-340
        ``administrative_condition`` envelope key.
        """

        try:
            value = json.loads(text)
        except json.JSONDecodeError as error:
            raise VerdictError("verdict is not valid JSON") from error
        if not isinstance(value, dict):
            raise VerdictError("verdict root must be an object")
        present = set(value)
        # INFRA-340 Sol correction e64b01cc: every base key is still
        # required and nothing outside the base plus the ONE optional
        # ``administrative_condition`` key is ever tolerated -- the same
        # strict-either-way check as before, widened by exactly one key.
        missing = _ENVELOPE_KEYS - present
        unexpected = present - _ENVELOPE_KEYS - _OPTIONAL_ENVELOPE_KEYS
        if missing or unexpected:
            bad = sorted(missing | unexpected)[0]
            raise VerdictError(f"verdict document field {bad} is invalid")
        # INFRA-200: normalize BEFORE the durable-value membership check, so
        # the canonical reviewer-facing labels ACCEPT, ACCEPT_WITH_REVIEWER_FIX,
        # and REWORK_REQUIRED are accepted here too, each collapsing to its
        # durable value; the original label (and the reviewer_fix marker for
        # ACCEPT_WITH_REVIEWER_FIX) is retained below in ``verdict_json``.
        verdict, label_marker = normalize_verdict(value["verdict"])
        binding = _parse_binding(value)
        for field in ("repository", "branch", "reviewed_sha"):
            if getattr(binding, field) != getattr(expected, field):
                raise VerdictError(
                    f"verdict {field} does not match the admitted candidate"
                )
        raw_packets = value["packets"]
        if not isinstance(raw_packets, list):
            raise VerdictError("verdict packets must be an array")
        packets = tuple(_parse_packet(entry) for entry in raw_packets)
        for packet in packets:
            if (
                packet.repository != expected.repository
                or packet.branch != expected.branch
                or packet.reviewed_sha != expected.reviewed_sha
            ):
                raise VerdictError(
                    "correction packet does not match the admitted candidate"
                )
        if verdict == "approved" and packets:
            raise VerdictError(
                "any Critical or Important finding requires "
                "corrections_required"
            )
        if verdict == "corrections_required" and not packets:
            raise VerdictError(
                "corrections_required requires at least one correction packet"
            )
        # INFRA-340 Sol correction e64b01cc: the optional typed
        # administrative-condition marker. Never inferred -- present only
        # when the reviewer's document carries it verbatim, one of the
        # closed :data:`ADMINISTRATIVE_CONDITIONS` values, and only on a
        # corrections_required verdict (an approved verdict has nothing to
        # mark administrative).
        administrative_condition: str | None = None
        if "administrative_condition" in value:
            raw_condition = value["administrative_condition"]
            if (
                not isinstance(raw_condition, str)
                or raw_condition not in ADMINISTRATIVE_CONDITIONS
            ):
                raise VerdictError(
                    "verdict administrative_condition is invalid"
                )
            if verdict != "corrections_required":
                raise VerdictError(
                    "administrative_condition requires corrections_required"
                )
            administrative_condition = raw_condition
        # The parsed payload that ends up in submitted_verdicts.verdict_json:
        # the exact envelope, with ``verdict`` normalized to the durable
        # value and the original-label marker merged in. Existing durable
        # inputs round-trip unchanged in substance — ``label`` merely
        # restates ``verdict`` and no ``reviewer_fix`` key is added.
        document = {**value, "verdict": verdict, **label_marker}
        return cls(
            verdict=verdict,
            repository=binding.repository,
            branch=binding.branch,
            pr_number=0,
            reviewed_sha=binding.reviewed_sha,
            packets=packets,
            administrative_condition=administrative_condition,
            verdict_json=json.dumps(document, sort_keys=True),
        )

    @classmethod
    def from_stored(
        cls, verdict_json: str, *, expected: VerdictBinding
    ) -> ReviewVerdict:
        """Re-derive a :class:`ReviewVerdict` from an already-durable,
        already-normalized stored document.

        INFRA-283 slice D: the stored-form accessor. ``verdict_json`` is
        ``submitted_verdicts.verdict_json`` (or an identical copy held in
        ``reviews``) -- :meth:`from_wire`'s own output, normalized to its
        durable value with the INFRA-200 ``label``/``reviewer_fix``
        markers merged in. :meth:`from_wire`'s envelope-key check is
        exact against the five base fields (plus the one optional
        ``administrative_condition`` key) and rejects those two additive
        markers outright, so every re-parse of a durable row strips them
        back out first, through :func:`settlement_ready_verdict_json`,
        the ONE shared helper -- so this accessor and the callers that
        used to inline that same two-step sequence can never disagree
        about what the stored bytes mean.
        """

        return cls.from_wire(
            settlement_ready_verdict_json(verdict_json), expected=expected
        )


#: INFRA-200's additive, persisted-only envelope markers. ``parse_verdict``
#: checks the envelope keys EXACTLY against its five base fields and
#: rejects these two outright, so any re-parse of a durably stored
#: verdict document must strip them first.
VERDICT_MARKER_KEYS = ("label", "reviewer_fix")


def settlement_ready_verdict_json(verdict_json: str) -> str:
    """Strip :data:`VERDICT_MARKER_KEYS` so a durably stored, already
    normalized verdict document can be re-parsed.

    ``submitted_verdicts.verdict_json`` stores ``ReviewVerdict.
    verdict_json`` -- :func:`parse_verdict`'s own envelope, normalized to
    its durable value with the original reviewer-facing label (and, for
    ``ACCEPT_WITH_REVIEWER_FIX``, ``reviewer_fix: true``) merged in --
    but :func:`parse_verdict`'s own envelope-key check is exact against
    the five base fields and rejects those two additive keys. EVERY
    re-parse of a durable row (``MergerTurnService._settle_wake``, its
    duplicate resolution, and ``ReviewService.recover_submitted_verdict``)
    must therefore strip them back out first, through this one shared
    helper, so the three paths can never disagree about what the stored
    bytes mean. Anything that is not a JSON object -- the idle terminal
    report, or malformed text :func:`parse_verdict` itself must reject --
    passes through completely unchanged.
    """

    try:
        value = json.loads(verdict_json)
    except json.JSONDecodeError:
        return verdict_json
    if not isinstance(value, dict):
        return verdict_json
    if not any(key in value for key in VERDICT_MARKER_KEYS):
        return verdict_json
    filtered = {k: v for k, v in value.items() if k not in VERDICT_MARKER_KEYS}
    return json.dumps(filtered, sort_keys=True)


def parse_turn_report(
    text: str, *, expected: VerdictBinding
) -> ReviewVerdict | None:
    """Parse one completed Merger turn report.

    Returns ``None`` for the exact human-readable terminal/idle report
    report — the turn is complete with no active goal continuation — or the
    bound structured verdict. The exact legacy idle token in
    :data:`LEGACY_IDLE_TERMINAL_REPORTS` also returns ``None``
    (migration compatibility for a Merger thread provisioned under the
    previous generation), matched verbatim only — never as a substring
    or prefix of a longer report. The forbidden pause token and any
    advisory free text fail closed.
    """

    stripped = text.strip()
    if stripped == IDLE_TERMINAL_REPORT:
        return None
    if stripped in LEGACY_IDLE_TERMINAL_REPORTS:
        return None
    if _FORBIDDEN_PAUSE_REPORT in stripped:
        raise VerdictError(
            "forbidden pause report: an idle Merger must complete the turn "
            f"with {IDLE_TERMINAL_REPORT} and no goal continuation"
        )
    return parse_verdict(text, expected=expected)


def parse_verdict(text: str, *, expected: VerdictBinding) -> ReviewVerdict:
    """Parse one structured verdict bound to the admitted candidate.

    Stale or foreign verdicts — any envelope or packet whose repository,
    branch, or reviewed SHA differs from the admitted candidate — fail
    closed. INFRA-217: the document carries no ``pr_number`` anywhere (a
    document still carrying one fails the strict key check); PR identity
    is discovered from GitHub by the submission path, which also owns
    the rule that an approval requires a discovered pull request at the
    exact reviewed head.

    INFRA-283 slice D: this is now a thin, behavior-identical alias for
    :meth:`ReviewVerdict.from_wire` -- the single place the parse itself
    happens -- kept so every existing caller and test that names
    ``parse_verdict`` keeps working unchanged.
    """

    return ReviewVerdict.from_wire(text, expected=expected)


def _parse_binding(value: dict[str, Any]) -> VerdictBinding:
    for field in ("repository", "branch"):
        if not isinstance(value[field], str) or not value[field]:
            raise VerdictError(f"verdict {field} is invalid")
    reviewed_sha = value["reviewed_sha"]
    if (
        not isinstance(reviewed_sha, str)
        or SHA_PATTERN.match(reviewed_sha) is None
    ):
        raise VerdictError("verdict reviewed_sha is invalid")
    return VerdictBinding(
        repository=value["repository"],
        branch=value["branch"],
        reviewed_sha=reviewed_sha,
    )


def packet_value_violation(entry: Any) -> str | None:
    """Describe how ``entry``'s VALUES violate the packet schema.

    This is the ONE authoritative statement of the ``CorrectionPacket``
    value constraints — the severity vocabulary, the non-empty required
    text, the 40-hex reviewed SHA, and the non-empty list of non-empty
    required tests. :func:`_parse_packet` enforces it on a reviewer's
    document and ``lead_outbox.packet_schema_violation`` enforces the
    same function on a stored durable packet, so no rule can hold in one
    place and not the other.

    Keys are deliberately NOT checked here: each caller owns its own key
    set (a stored packet additionally carries the stamped ``pr_number``)
    and both derive it from :data:`PACKET_KEYS`. ``None`` means every
    value is admissible.
    """

    summary_plain = entry.get("summary_plain")
    if "summary_plain" in entry and (
        not isinstance(summary_plain, str) or not summary_plain.strip()
    ):
        return "has an invalid summary_plain (a non-empty string when present)"
    severity = entry.get("severity")
    if severity not in SEVERITIES:
        return f"has an unknown severity {severity!r}"
    for field in _PACKET_TEXT_KEYS:
        value = entry.get(field)
        if not isinstance(value, str) or not value:
            return f"has an invalid {field} (a non-empty string is required)"
    reviewed_sha = entry.get("reviewed_sha")
    if (
        not isinstance(reviewed_sha, str)
        or SHA_PATTERN.match(reviewed_sha) is None
    ):
        return (
            "has an invalid reviewed_sha (40 lowercase hex characters are "
            "required)"
        )
    # JSON decoding only ever yields a list here; a tuple is admitted so
    # in-process callers holding the stored form need no conversion.
    tests = entry.get("required_tests")
    if (
        not isinstance(tests, list | tuple)
        or not tests
        or not all(isinstance(item, str) and item for item in tests)
    ):
        return (
            "has an invalid required_tests (a non-empty list of non-empty "
            "strings is required)"
        )
    return None


def _parse_packet(entry: Any) -> CorrectionPacket:
    if not isinstance(entry, dict):
        raise VerdictError("correction packet must be an object")
    keys = set(entry) - PACKET_OPTIONAL_KEYS
    if keys != PACKET_KEYS:
        unexpected = sorted(keys ^ PACKET_KEYS)[0]
        raise VerdictError(
            f"correction packet field {unexpected} is invalid"
        )
    violation = packet_value_violation(entry)
    if violation is not None:
        raise VerdictError(f"correction packet {violation}")
    return CorrectionPacket(
        severity=entry["severity"],
        repository=entry["repository"],
        branch=entry["branch"],
        pr_number=0,
        reviewed_sha=entry["reviewed_sha"],
        evidence=entry["evidence"],
        acceptance_criterion=entry["acceptance_criterion"],
        required_correction=entry["required_correction"],
        required_tests=tuple(entry["required_tests"]),
        summary_plain=entry.get("summary_plain"),
    )
