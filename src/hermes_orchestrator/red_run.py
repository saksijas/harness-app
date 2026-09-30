"""INFRA-578: the one open-red-run rule and the one repair-owner read.

The merge hold (``ReviewService._pull_request_merge_hold`` through
``CiWindow.red_run_items``), the board (``explain``) and the stall surface
(``stall_surface``) all ask the same two questions of ``ci_merge_ledger``:

* which merges of a repository's integration branch are still part of an
  open red CI run (:func:`open_red_rows`), and
* which ``ci_failure`` corrections, and which live CI repair wake, own a
  red merge's repair (:func:`repair_correction_ids`,
  :func:`repair_wake_owners`).

This module is the only implementation of both. It is plain SQL over any
reader with an ``execute`` method (a :class:`~hermes_orchestrator.db.Database`
or a read-only ``sqlite3`` connection with ``Row`` rows), and imports no
daemon module, so the read-only stall surface can use it too.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Protocol

#: ``ci_repair_wakes`` states in which a CI repair is still in the Merger's
#: custody (registered or delivered, not yet repaired, escalated or
#: retired). The same pair ``ci-repair-escalate`` can still take.
LIVE_REPAIR_WAKE_STATES = ("pending", "delivered")


class Reader(Protocol):
    def execute(
        self, sql: str, parameters: tuple[object, ...] = ()
    ) -> sqlite3.Cursor: ...


#: Every ``failed`` row, and every ``corrected`` row with no ``resolved``
#: row recorded after it on the same project, repository and integration
#: branch. ``corrected`` closes a row for its repair (a rework admitted, a
#: successor or corrective merge bound) long before that repair lands
#: green; only a later green merge proves the branch head green again.
#: The ``resolved`` rows recorded after ``red`` on its project, repository
#: and integration branch -- the green merges that close ``red``'s run.
#: Shared by :data:`_OPEN_RED_ROW_SQL` and :func:`red_base_folds`, so both
#: segment runs by the one rule.
_LATER_GREEN_SQL = (
    "FROM ci_merge_ledger AS green WHERE green.project_key = red.project_key "
    "AND green.repository = red.repository "
    "AND green.integration_branch = red.integration_branch "
    "AND green.state = 'resolved' AND (green.recorded_at > red.recorded_at "
    "OR (green.recorded_at = red.recorded_at AND green.rowid > red.rowid))"
)
_OPEN_RED_ROW_SQL = (
    "SELECT project_key, repository, pr_number, merge_sha, "
    "integration_branch, candidate_sha, candidate_branch, state, reason, "
    "packet_json, correction_json, recorded_at "
    "FROM ci_merge_ledger AS red WHERE (red.state = 'failed' "
    "OR (red.state = 'corrected' AND NOT EXISTS (SELECT 1 " + _LATER_GREEN_SQL + ")))"
)


def open_red_rows(
    reader: Reader,
    *,
    project_key: str | None = None,
    repository: str | None = None,
    integration_branch: str | None = None,
) -> list[Any]:
    """The ``ci_merge_ledger`` rows still part of an open red run, in
    recording order, optionally narrowed to one project, repository and
    integration branch. A run is keyed by ``(project_key, repository,
    integration_branch)``: a red row on one repository never joins another
    repository's run of the same branch name. Read-only."""

    clauses: list[str] = []
    parameters: list[object] = []
    for column, value in (
        ("project_key", project_key),
        ("repository", repository),
        ("integration_branch", integration_branch),
    ):
        if value is not None:
            clauses.append(f"red.{column} = ?")
            parameters.append(value)
    where = "".join(f" AND {clause}" for clause in clauses)
    return list(
        reader.execute(
            _OPEN_RED_ROW_SQL + where + " ORDER BY red.recorded_at ASC, red.rowid ASC",
            tuple(parameters),
        ).fetchall()
    )


def decoded_json(value: Any) -> dict[str, Any]:
    """A stored JSON object column, or ``{}`` when absent or unreadable."""

    if not value:
        return {}
    try:
        decoded = json.loads(str(value))
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _covered_records(decoded: dict[str, Any]) -> list[dict[str, Any]]:
    red_base = decoded.get("red_base")
    covered = red_base.get("covered") if isinstance(red_base, dict) else None
    if not isinstance(covered, dict):
        return []
    return [each for each in covered.values() if isinstance(each, dict)]


def repair_correction_ids(
    reader: Reader, project_key: str, merge_sha: str
) -> tuple[str, ...]:
    """The ``ci_failure`` corrections that own a red merge's repair: the
    row's own stored ``correction_id`` (its Builder escalation), the
    correction its closing binding names (``correction_json``, written when
    ``CiWindow.close_failure_for_rework`` moves it to ``corrected``), and
    every red-base owner's correction its ``red_base.covered`` record
    names. ``()`` for an unknown merge."""

    row = reader.execute(
        "SELECT packet_json, correction_json FROM ci_merge_ledger "
        "WHERE project_key = ? AND merge_sha = ?",
        (project_key, merge_sha),
    ).fetchone()
    if row is None:
        return ()
    decoded = decoded_json(row["packet_json"])
    binding = decoded_json(row["correction_json"])
    owners: list[str] = []

    def add(owner: object) -> None:
        if isinstance(owner, str) and owner and owner not in owners:
            owners.append(owner)

    add(decoded.get("correction_id"))
    add(binding.get("correction_id"))
    for each in _covered_records(decoded):
        add(each.get("correction_id"))
    return tuple(owners)


def repair_wake_owners(
    reader: Reader, project_key: str, merge_sha: str
) -> tuple[tuple[str, str], ...]:
    """``(wake merge sha, state)`` of each live CI repair wake owning a red
    merge's repair: the merge's own wake, and each Merger-routed red base's
    wake its ``red_base.covered`` record names (``ci_repair_wake``). Only
    wakes still in :data:`LIVE_REPAIR_WAKE_STATES` count."""

    row = reader.execute(
        "SELECT packet_json FROM ci_merge_ledger "
        "WHERE project_key = ? AND merge_sha = ?",
        (project_key, merge_sha),
    ).fetchone()
    shas = [merge_sha]
    if row is not None:
        for each in _covered_records(decoded_json(row["packet_json"])):
            owner = each.get("ci_repair_wake")
            if isinstance(owner, str) and owner and owner not in shas:
                shas.append(owner)
    placeholders = ",".join("?" for _ in LIVE_REPAIR_WAKE_STATES)
    owners: list[tuple[str, str]] = []
    for sha in shas:
        wake = reader.execute(
            "SELECT state FROM ci_repair_wakes WHERE project_key = ? "
            f"AND merge_sha = ? AND state IN ({placeholders})",
            (project_key, sha, *LIVE_REPAIR_WAKE_STATES),
        ).fetchone()
        if wake is not None:
            owners.append((sha, str(wake["state"])))
    return tuple(owners)


def newest_wake_covered_row(
    reader: Reader, project_key: str, wake_merge_sha: str
) -> Any | None:
    """INFRA-578 packet 4: the newest ledger row (``merge_sha``, ``state``)
    whose ``red_base.covered`` record names ``wake_merge_sha``'s CI repair
    wake as an owner (``ci_repair_wake``) -- the inverse of
    :func:`repair_wake_owners`. A Merger-routed red base is ``corrected``
    (superseded) while its wake still owns this row's repair, so
    ``ci-repair-merged`` binds the corrective to this row and
    ``ci-repair-escalate`` accepts the base. ``None`` when no row names it.
    Read-only; any state, so a replay still finds the row it bound."""

    return reader.execute(
        "SELECT row.merge_sha, row.state FROM ci_merge_ledger AS row, "
        "json_each(CASE WHEN json_valid(row.packet_json) "
        "THEN row.packet_json END, '$.red_base.covered') AS covered "
        "WHERE row.project_key = ? AND row.merge_sha != ? "
        "AND json_extract(covered.value, '$.ci_repair_wake') = ? "
        "ORDER BY row.recorded_at DESC, row.rowid DESC LIMIT 1",
        (project_key, wake_merge_sha, wake_merge_sha),
    ).fetchone()


#: ``lead_corrections`` states in which a correction still owns its repair.
OPEN_CORRECTION_STATES = ("pending", "acknowledged")


def open_repair_owners(
    reader: Reader, project_key: str, merge_sha: str
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """The owners still holding a red merge's repair: the
    :func:`repair_correction_ids` whose ``lead_corrections`` row is still
    open (pending or acknowledged), and the :func:`repair_wake_owners`.
    Both empty means nobody owns the repair yet."""

    placeholders = ",".join("?" for _ in OPEN_CORRECTION_STATES)
    corrections = tuple(
        correction_id
        for correction_id in repair_correction_ids(reader, project_key, merge_sha)
        if reader.execute(
            "SELECT 1 FROM lead_corrections WHERE correction_id = ? "
            f"AND state IN ({placeholders})",
            (correction_id, *OPEN_CORRECTION_STATES),
        ).fetchone()
        is not None
    )
    return corrections, repair_wake_owners(reader, project_key, merge_sha)


def describe_repair_owners(reader: Reader, project_key: str, merge_sha: str) -> str:
    """One human line naming who owns a red merge's repair, for the merge
    hold's detail and the stall hint."""

    corrections, wakes = open_repair_owners(reader, project_key, merge_sha)
    parts = [f"correction {each}" for each in corrections] + [
        f"CI repair wake {sha} ({state})" for sha, state in wakes
    ]
    if not parts:
        return "no repair owner yet"
    return "repair owned by " + ", ".join(parts)


#: ``merge.INTEGRATION_HEAD_RED`` (not imported: this module imports no
#: daemon module); ``tests/test_explain.py`` pins the two equal.
INTEGRATION_HEAD_RED_CODE = "integration_head_red"


def held_settlements(
    reader: Reader, *, project_key: str | None = None
) -> list[dict[str, Any]]:
    """INFRA-578 packet 3: approved reviews whose merge the pre-merge hold
    is deferring with ``integration_head_red``.

    Derived, never stored as a state: a ``recorded`` settlement of an
    ``approved`` review whose NEWEST ``settlement.released`` event carries
    a deferral reason naming the hold (``ReviewService`` journals it on
    every deferral), while its repository still has an open red run
    (:func:`open_red_rows`) on the integration branch that release event
    names (the project's, journaled with the deferral; an older event
    without it reads every branch). A later non-deferral release, the run
    closing, or the review moving on all end it. Each entry names the
    settlement/review id, issue, repository, the settlement's
    ``created_at`` and the first red row the hold reads (``red_merge_sha``,
    ``red_branch``). Read-only."""

    where = " AND s.project_key = ?" if project_key is not None else ""
    rows = reader.execute(
        "SELECT s.settlement_id, s.project_key, s.issue_id, s.repository, "
        "s.created_at, (SELECT e.payload_json "
        "FROM events AS e WHERE e.aggregate_type = 'merge_settlement' "
        "AND e.aggregate_id = s.settlement_id "
        "AND e.event_type = 'settlement.released' "
        "ORDER BY e.sequence DESC LIMIT 1) AS release_payload "
        "FROM merge_settlements AS s JOIN reviews AS r "
        "ON r.review_id = s.settlement_id "
        "WHERE s.state = 'recorded' AND r.state = 'approved'"
        + where
        + " ORDER BY s.created_at ASC, s.rowid ASC",
        () if project_key is None else (project_key,),
    ).fetchall()
    held: list[dict[str, Any]] = []
    for row in rows:
        release = decoded_json(row["release_payload"])
        reason = release.get("reason")
        if not isinstance(reason, str) or INTEGRATION_HEAD_RED_CODE not in reason:
            continue
        branch = release.get("integration_branch")
        red = open_red_rows(
            reader,
            project_key=str(row["project_key"]),
            repository=str(row["repository"]),
            integration_branch=branch if isinstance(branch, str) else None,
        )
        if not red:
            continue
        held.append(
            {
                "settlement_id": str(row["settlement_id"]),
                "project_key": str(row["project_key"]),
                "issue_id": str(row["issue_id"]),
                "repository": str(row["repository"]),
                "created_at": str(row["created_at"]),
                "red_merge_sha": str(red[0]["merge_sha"]),
                "red_branch": str(red[0]["integration_branch"]),
            }
        )
    return held


#: INFRA-601: the ``parked_reason`` prefix ``build_graph`` gives a rework
#: packet whose ``ci_failure`` correction :func:`red_base_folds` folds into
#: its red run's one repair.
RED_BASE_FOLDED_PREFIX = "folded into red-base repair"


@dataclass(frozen=True, slots=True)
class RedBaseFold:
    """INFRA-601: one ``ci_failure`` correction that is not its own repair.

    Its merge landed in a red run whose failure it only repeats, so the
    run's one repair (``unit_merge_sha``'s owner) is its repair too.
    ``green_merge_sha`` is the ``resolved`` row that closed the run, or
    ``None`` while the run is still open.
    """

    correction_id: str
    issue_id: str
    merge_sha: str
    repository: str
    integration_branch: str
    unit_merge_sha: str
    unit_owner: str
    head_merge_sha: str
    green_merge_sha: str | None
    row_state: str

    @property
    def parked_reason(self) -> str:
        where = (
            f"green at {self.green_merge_sha}"
            if self.green_merge_sha is not None
            else f"head {self.head_merge_sha} still fails the same groups"
        )
        return (
            f"{RED_BASE_FOLDED_PREFIX} {self.unit_owner} "
            f"(merge {self.unit_merge_sha}); {where}"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "correction_id": self.correction_id,
            "issue_id": self.issue_id,
            "merge_sha": self.merge_sha,
            "repository": self.repository,
            "integration_branch": self.integration_branch,
            "unit_merge_sha": self.unit_merge_sha,
            "unit_owner": self.unit_owner,
            "head_merge_sha": self.head_merge_sha,
            "green_merge_sha": self.green_merge_sha,
            "row_state": self.row_state,
        }


def _row_group_aliases(packet_json: Any) -> list[set[str]]:
    """Every root-cause group one ledger row's full failure holds (its
    ``red_base`` basis plus any later group), as alias sets. Lazy import:
    this module imports no daemon module at import time."""

    from hermes_orchestrator.ci_window import (
        _decoded_packet,
        _packet_groups,
        _red_base_basis,
        group_aliases,
    )

    decoded = _decoded_packet(packet_json)
    groups = [
        *_packet_groups(_red_base_basis(decoded)),
        *_packet_groups(decoded),
    ]
    aliases: list[set[str]] = []
    for group in groups:
        each = group_aliases(group)
        if each not in aliases:
            aliases.append(each)
    return aliases


def _shares_every_group(row: list[set[str]], other: list[set[str]]) -> bool:
    """Every group of ``row`` answers to some group of ``other``."""

    return bool(row) and all(
        any(group & candidate for candidate in other) for group in row
    )


def red_base_folds(reader: Reader, project_key: str) -> dict[str, RedBaseFold]:
    """INFRA-601: the open ``ci_failure`` corrections that are NOT their
    own repair, keyed by correction id.

    **Runs.** The :func:`open_red_rows` rule, per ``(repository,
    integration_branch)``. The OPEN run is exactly :func:`open_red_rows`.
    A CLOSED run is the ``failed`` and ``corrected`` rows whose first
    later ``resolved`` row (:data:`_LATER_GREEN_SQL`, the same witness
    that takes a ``corrected`` row out of :func:`open_red_rows`) is the
    same green merge. A ``failed`` row stays in the open run whatever
    green lands after it, so it is never a closed-run fold: only a
    ``corrected`` row can be one.

    **The one repair unit.** The run's earliest row whose repair owner is
    live -- the owner rule ``CiWindow.cover_by_red_base`` applies: its own
    correction's repair lineage is live
    (``ci_window.ci_correction_repair_live``: open, or continued by a fix
    still in flight) or its CI repair wake is live. In a closed run an
    owner whose fix landed green (``ci_window.
    ci_correction_repaired_green``, or a ``repaired`` wake) still counts,
    so the unit a run had while open is the unit it keeps once its own
    repair closes it: an earlier row was not live while the run was open
    and cannot become live after, so the live unit's correction never
    becomes a fold. A correction that is any run's unit is never a fold.

    **Folded.** A later row of the same run whose own open ``ci_failure``
    correction is a different correction, when every root-cause group of
    that row's full failure answers to a group of the unit row AND of the
    run's head (its newest row). Such a merge only repeats the head
    failure the unit already repairs. A row failing any other group is a
    new failure and keeps its own repair.

    Open-run folds are what ``build_graph`` parks. Closed-run folds
    (``green_merge_sha`` set) are only settlement candidates for
    ``ReviewService.settle_folded_red_base_corrections``, which proves the
    green itself; the graph never parks them, so a refused or skipped
    settlement leaves the correction dispatchable. Read-only; no open
    ``ci_failure`` correction in the project costs one query.
    """

    placeholders = ",".join("?" for _ in OPEN_CORRECTION_STATES)
    open_ci = {
        str(row["correction_id"]): str(row["issue_id"])
        for row in reader.execute(
            "SELECT correction_id, issue_id FROM lead_corrections "
            "WHERE project_key = ? AND source = 'ci_failure' "
            f"AND state IN ({placeholders})",
            (project_key, *OPEN_CORRECTION_STATES),
        ).fetchall()
    }
    if not open_ci:
        return {}
    wake_states = {
        str(row["merge_sha"]): str(row["state"])
        for row in reader.execute(
            "SELECT merge_sha, state FROM ci_repair_wakes WHERE project_key = ?",
            (project_key,),
        ).fetchall()
    }

    #: (rows in recording order, closing green merge sha or None).
    runs: list[tuple[list[Any], str | None]] = []
    open_runs: dict[tuple[str, str], list[Any]] = {}
    for row in open_red_rows(reader, project_key=project_key):
        key = (str(row["repository"]), str(row["integration_branch"]))
        open_runs.setdefault(key, []).append(row)
    runs.extend((rows, None) for rows in open_runs.values())
    closed_runs: dict[tuple[str, str, str], list[Any]] = {}
    for row in reader.execute(
        "SELECT red.merge_sha, red.repository, red.integration_branch, "
        "red.state, red.packet_json, (SELECT green.merge_sha "
        + _LATER_GREEN_SQL
        + " ORDER BY green.recorded_at ASC, green.rowid ASC LIMIT 1) "
        "AS closing_green FROM ci_merge_ledger AS red "
        "WHERE red.project_key = ? AND red.state IN ('failed', 'corrected') "
        "ORDER BY red.recorded_at ASC, red.rowid ASC",
        (project_key,),
    ).fetchall():
        if row["closing_green"] is None:
            continue
        key = (
            str(row["repository"]),
            str(row["integration_branch"]),
            str(row["closing_green"]),
        )
        closed_runs.setdefault(key, []).append(row)
    runs.extend((rows, key[2]) for key, rows in closed_runs.items())

    from hermes_orchestrator.ci_window import (
        ci_correction_repair_live,
        ci_correction_repaired_green,
    )

    live: dict[str, bool] = {}
    repaired: dict[str, bool] = {}

    def owned(sha: str, correction: object, closed: bool) -> bool:
        wake = wake_states.get(sha)
        if wake in LIVE_REPAIR_WAKE_STATES or (closed and wake == "repaired"):
            return True
        if not isinstance(correction, str) or not correction:
            return False
        if correction not in live:
            live[correction] = ci_correction_repair_live(
                reader, project_key=project_key, correction_id=correction
            )
        if live[correction] or not closed:
            return live[correction]
        if correction not in repaired:
            repaired[correction] = ci_correction_repaired_green(
                reader, project_key=project_key, correction_id=correction
            )
        return repaired[correction]

    #: Per run: (run, green, unit row, own correction per merge sha).
    units: list[tuple[list[Any], str | None, Any, dict[str, object]]] = []
    unit_corrections: set[str] = set()
    for run, green in runs:
        own = {
            str(row["merge_sha"]): decoded_json(row["packet_json"]).get("correction_id")
            for row in run
        }
        if not any(own.get(str(row["merge_sha"])) in open_ci for row in run):
            continue
        unit = next(
            (
                row
                for row in run
                if owned(
                    str(row["merge_sha"]),
                    own.get(str(row["merge_sha"])),
                    green is not None,
                )
            ),
            None,
        )
        if unit is None:
            continue
        units.append((run, green, unit, own))
        unit_correction = own.get(str(unit["merge_sha"]))
        if isinstance(unit_correction, str) and unit_correction:
            unit_corrections.add(unit_correction)

    folds: dict[str, RedBaseFold] = {}
    for run, green, unit, own in units:
        unit_sha = str(unit["merge_sha"])
        unit_correction = own.get(unit_sha)
        unit_owner = (
            f"correction {unit_correction}"
            if isinstance(unit_correction, str) and unit_correction
            else f"CI repair wake {unit_sha}"
        )
        unit_groups = _row_group_aliases(unit["packet_json"])
        head = run[-1]
        head_groups = _row_group_aliases(head["packet_json"])
        after_unit = False
        for row in run:
            sha = str(row["merge_sha"])
            if sha == unit_sha:
                after_unit = True
                continue
            correction = own.get(sha)
            if (
                not after_unit
                or not isinstance(correction, str)
                or correction not in open_ci
                or correction in unit_corrections
                or correction in folds
                or (green is not None and str(row["state"]) != "corrected")
            ):
                continue
            groups = _row_group_aliases(row["packet_json"])
            if not (
                _shares_every_group(groups, unit_groups)
                and _shares_every_group(groups, head_groups)
            ):
                continue
            folds[correction] = RedBaseFold(
                correction_id=correction,
                issue_id=open_ci[correction],
                merge_sha=sha,
                repository=str(row["repository"]),
                integration_branch=str(row["integration_branch"]),
                unit_merge_sha=unit_sha,
                unit_owner=unit_owner,
                head_merge_sha=str(head["merge_sha"]),
                green_merge_sha=green,
                row_state=str(row["state"]),
            )
    return folds
