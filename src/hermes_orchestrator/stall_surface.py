"""INFRA-578 item 3: the stall-surface daemon job.

A Builder seat once waited about 8 hours for a Coordinator confirm and
nothing surfaced it. This module is a cheap, read-only, LLM-free
background job (registered in ``config/jobs.yaml`` exactly like
``token-census``/``token-cost``, see :mod:`hermes_orchestrator.jobs_migration`)
that scans the state db each run for five stall shapes and writes a
summary:

* ``review_wait`` -- a review packet still waiting on the Reviewer (an
  unterminated row in ``wake_deliveries``) for longer than
  :data:`REVIEW_WAIT_STALL_MINUTES` since the row was CREATED.
  ``updated_at`` is not used: it moves on every claim, delivery or
  requeue, so a wake that keeps being re-delivered would never age.
* ``ci_red`` -- an open red CI run past :data:`CI_RED_STALL_MINUTES`,
  read through :func:`hermes_orchestrator.red_run.open_red_rows`, the one
  open-red-run rule the merge hold and the board also use. One stall per
  ``(project, repository, integration branch)`` run, naming its latest
  row and aged from the run root's ``recorded_at`` (merge time: the
  ledger records no "went red" time, and ``updated_at`` moves on every
  ``packet_json`` rewrite of a row that stays red). The hint names the
  repair owner :func:`hermes_orchestrator.red_run.open_repair_owners`
  reads -- an open correction (including one recorded only in
  ``correction_json``) is named, never escalated again;
  ``ci-repair-escalate`` only when a live repair wake and no open
  correction own it; otherwise the supported read.
* ``lead_idle`` -- a live lead seat that is idle
  (:func:`hermes_orchestrator.lead_wakes.seat_is_idle`: its last
  ``lead_turn.stopped`` is newer than any turn start) and has been for
  longer than :data:`LEAD_IDLE_STALL_MINUTES`, while it has an
  outstanding ask for the Coordinator: a pending gating
  ``operator_decisions`` row on its cell (how a Builder/Merger
  ``coordinator_action`` request is recorded), or a ``blocked`` /
  ``handoff_required`` terminal wake committed in its last turn. A
  busy seat, a seat whose newer turn moved past the ask, or a seat with
  no ask is not listed. Aged from the later of the last stop and the
  ask.
* ``held_merge`` -- an approved review whose merge the pre-merge hold is
  deferring with ``integration_head_red``
  (:func:`hermes_orchestrator.red_run.held_settlements`) for longer than
  :data:`REVIEW_WAIT_STALL_MINUTES`. Its hint is the command that
  re-reads the red head.
* ``integrity_check_failed`` -- INFRA-616: the last run of the
  ``integrity-check`` background job (the full ``PRAGMA
  integrity_check`` that startup no longer runs) exited non-zero or was
  killed at its deadline. Read from its own ``background_jobs`` row, so
  no threshold: the failure is surfaced from the moment the run settles
  until a later run exits 0. Its hint names ``explain job`` and the
  job's log, where the failing lines are.

The job never creates a packet or a correction and never calls an LLM:
it reads over a strictly read-only ``mode=ro`` SQLite connection
(exactly :func:`hermes_orchestrator.token_census.merged_candidates_by_project`'s
pattern) and writes the summary atomically -- a temp file then
``Path.replace`` (exactly
:func:`hermes_orchestrator.jobs_migration._write_config`'s pattern), with sorted
keys, so a replay of an unchanged db at the same ``now`` produces a
byte-identical file. It is surfaced two ways: the file is what the
Coordinator watches under the state dir, and ``board``/``explain``
(``cli.py``'s ``_explain_or_board``) render a "Stalls" section from the
same summary. ``--db`` and ``--out`` default to ``state.db`` and
:data:`STALL_SUMMARY_RELATIVE_PATH` under the global ``--state-dir``.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.integrity_check import INTEGRITY_CHECK_JOB_NAME
from hermes_orchestrator.lead_wakes import seat_is_idle
from hermes_orchestrator.operator_decisions import GATING_PENDING_DECISION_SQL
from hermes_orchestrator.red_run import (
    INTEGRATION_HEAD_RED_CODE,
    Reader,
    held_settlements,
    open_red_rows,
    open_repair_owners,
)
from hermes_orchestrator.refusals import INTEGRATION_HEAD_CLEAR_COMMAND

#: Thresholds, in minutes -- module constants per INFRA-578.
REVIEW_WAIT_STALL_MINUTES = 15
CI_RED_STALL_MINUTES = 15
LEAD_IDLE_STALL_MINUTES = 30

#: The job's registered name in config/jobs.yaml / background_jobs.
STALL_SURFACE_JOB_NAME = "stall-surface"

#: How often the job runs. Well under the smallest threshold (15m) so a
#: stall is never late by more than one tick.
STALL_SURFACE_INTERVAL_SECONDS = 300

#: The file the Coordinator watches, under the state dir -- named like
#: stray_report's ``<state_dir>/stray-report/emissions.jsonl`` and
#: usage's ``<state_dir>/usage/token-latest.md``.
STALL_SUMMARY_RELATIVE_PATH = Path("stalls") / "stall-summary.json"

#: The state dir used when neither ``--state-dir`` nor ``--db``/``--out``
#: is given -- the same default as ``cli._intake_state_dir``.
DEFAULT_STATE_DIR = Path.home() / ".local" / "share" / "hermes-orchestrator"

#: wake_deliveries states that still hold reviewer work -- exactly
#: ``project_decommission.WAKE_NONTERMINAL_STATES``. ``publication_refused``
#: (a no-further-action state written by ``codex_merger.py``) is absent
#: from both: the Reviewer is not waiting on it.
_WAKE_NONTERMINAL_STATES = (
    "pending",
    "claimed",
    "delivered",
    "admitted",
    "review_held",
    "stalled",
)

#: project_cells' LIVE states -- exactly ``cells._ACTIVE_CELL_STATES`` (and
#: the ``one_active_cell_per_project`` index predicate). A seat on a cell
#: that has gone terminal is not a live lead idling.
_LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")

#: ``lead_terminal_wakes`` kinds a lead commits when its turn ends on an
#: ask only the Coordinator can answer. (``coordinator_action`` wakes are
#: addressed to the Coordinator's own session; their ask is the
#: ``operator_decisions`` row, read separately.)
_COORDINATOR_ASK_WAKE_KINDS = ("blocked", "handoff_required")


@dataclass(frozen=True, slots=True)
class Stall:
    """One stalled thing: identity, how long, and how it clears."""

    trigger: str
    identity: str
    since: str
    age_seconds: float
    hint: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "trigger": self.trigger,
            "identity": self.identity,
            "since": self.since,
            "age_seconds": self.age_seconds,
            "hint": self.hint,
        }


@dataclass(frozen=True, slots=True)
class StallSummary:
    """One run's stalls, plus when it ran."""

    generated_at: str
    stalls: tuple[Stall, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "stalls": [stall.as_dict() for stall in self.stalls],
        }


def _parse_timestamp(stamp: str) -> datetime:
    moment = datetime.fromisoformat(stamp)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def _age_seconds(since: datetime, now: datetime) -> float:
    return max(0.0, (now - since).total_seconds())


def _review_wait_stalls(reader: Reader, now: datetime) -> list[Stall]:
    placeholders = ",".join("?" for _ in _WAKE_NONTERMINAL_STATES)
    rows = reader.execute(
        "SELECT project_key, event_id, issue_id, state, created_at "
        f"FROM wake_deliveries WHERE state IN ({placeholders}) "
        "ORDER BY created_at ASC",
        _WAKE_NONTERMINAL_STATES,
    ).fetchall()
    threshold_seconds = REVIEW_WAIT_STALL_MINUTES * 60
    stalls: list[Stall] = []
    for row in rows:
        since = _parse_timestamp(str(row["created_at"]))
        age = _age_seconds(since, now)
        if age <= threshold_seconds:
            continue
        stalls.append(
            Stall(
                trigger="review_wait",
                identity=(
                    f"{row['project_key']}/{row['issue_id']} review wake "
                    f"{row['event_id']} ({row['state']})"
                ),
                since=str(row["created_at"]),
                age_seconds=age,
                hint=(
                    "pending Reviewer action; clears once the bound seat completes it"
                ),
            )
        )
    return stalls


def _ci_red_hint(reader: Reader, row: Any) -> str:
    """The next step for one open red run's latest row.

    * an open correction owns the repair (the row's own, the one its
      ``correction_json`` binding names, or a covering red base's): name
      the owners and the supported read -- escalating again would only
      append a duplicate correction;
    * no open correction, and a live CI repair wake owns it (the row's
      own, or a Merger-routed red base's): ``ci-repair-escalate`` for
      that wake;
    * otherwise the supported read, ``explain issue <issue>``, or
      ``board`` when no review names the merge.
    """

    project_key = str(row["project_key"])
    merge_sha = str(row["merge_sha"])
    issue = reader.execute(
        "SELECT issue_id FROM reviews WHERE project_key = ? AND merge_sha = ? "
        "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (project_key, merge_sha),
    ).fetchone()
    read = (
        f"explain issue {issue['issue_id']}"
        if issue is not None
        else f"board --project {project_key}"
    )
    corrections, wakes = open_repair_owners(reader, project_key, merge_sha)
    if corrections:
        named = ", ".join(
            f"{correction_id} ({_correction_issue(reader, correction_id)})"
            for correction_id in corrections
        )
        return f"repair owned by open correction {named}; {read}"
    if wakes:
        wake_sha = wakes[0][0]
        reason = str(row["reason"] or "unresolved integration head")
        return (
            f"ci-repair-escalate --project {project_key} "
            f"--merge-sha {wake_sha} --reason {reason!r}"
        )
    return read


def _correction_issue(reader: Reader, correction_id: str) -> str:
    row = reader.execute(
        "SELECT issue_id FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    return "unknown issue" if row is None else str(row["issue_id"])


def _ci_red_stalls(reader: Reader, now: datetime) -> list[Stall]:
    # One stall per open run -- (project, repository, branch) -- naming
    # its latest row and aged from its root, so a branch that keeps
    # taking merges while red still surfaces.
    latest_by_run: dict[tuple[str, str, str], Any] = {}
    root_by_run: dict[tuple[str, str, str], str] = {}
    for row in open_red_rows(reader):
        key = (
            str(row["project_key"]),
            str(row["repository"]),
            str(row["integration_branch"]),
        )
        latest_by_run[key] = row
        root_by_run.setdefault(key, str(row["recorded_at"]))
    threshold_seconds = CI_RED_STALL_MINUTES * 60
    stalls: list[Stall] = []
    for key, row in latest_by_run.items():
        root_since = root_by_run[key]
        age = _age_seconds(_parse_timestamp(root_since), now)
        if age <= threshold_seconds:
            continue
        project_key, repository, branch = key
        merge_sha = str(row["merge_sha"])
        stalls.append(
            Stall(
                trigger="ci_red",
                identity=(
                    f"{project_key} integration head {merge_sha[:8]} "
                    f"({repository} {branch}) red"
                ),
                since=root_since,
                age_seconds=age,
                hint=_ci_red_hint(reader, row),
            )
        )
    return stalls


def _last_two_stops(reader: Reader, session_id: str) -> tuple[str | None, str | None]:
    rows = reader.execute(
        "SELECT occurred_at FROM events WHERE aggregate_type = 'lead_session' "
        "AND aggregate_id = ? AND event_type = 'lead_turn.stopped' "
        "ORDER BY occurred_at DESC, sequence DESC LIMIT 2",
        (session_id,),
    ).fetchall()
    stamps = [str(row["occurred_at"]) for row in rows]
    return (
        stamps[0] if stamps else None,
        stamps[1] if len(stamps) > 1 else None,
    )


def _coordinator_ask(
    reader: Reader,
    *,
    cell_id: str,
    session_id: str,
    previous_stop: str | None,
) -> tuple[str, str, str, str] | None:
    """``(issue, what, ask stamp, hint)`` of the newest outstanding ask a
    seat left for the Coordinator, else ``None``: a pending gating
    decision on its cell (open until answered, however many turns ago),
    or a ``blocked``/``handoff_required`` terminal wake committed in its
    LAST turn (after the stop before it) -- an older one a later turn
    moved past is not outstanding."""

    decision = reader.execute(
        "SELECT decision_id, issue_id, recorded_at FROM operator_decisions "
        "WHERE cell_id = ? AND " + GATING_PENDING_DECISION_SQL + " "
        "ORDER BY recorded_at DESC, rowid DESC LIMIT 1",
        (cell_id,),
    ).fetchone()
    if decision is not None:
        decision_id = str(decision["decision_id"])
        return (
            str(decision["issue_id"]),
            f"decision {decision_id}",
            str(decision["recorded_at"]),
            f"resolve pending operator decision {decision_id}",
        )
    placeholders = ",".join("?" for _ in _COORDINATOR_ASK_WAKE_KINDS)
    after = "" if previous_stop is None else " AND created_at > ?"
    wake = reader.execute(
        "SELECT wake_id, issue_id, kind, reason, created_at "
        "FROM lead_terminal_wakes WHERE cell_id = ? AND session_id = ? "
        f"AND kind IN ({placeholders}){after} "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (
            cell_id,
            session_id,
            *_COORDINATOR_ASK_WAKE_KINDS,
            *(() if previous_stop is None else (previous_stop,)),
        ),
    ).fetchone()
    if wake is None:
        return None
    return (
        str(wake["issue_id"]),
        f"{wake['kind']} wake {wake['wake_id']}",
        str(wake["created_at"]),
        f"answer the lead's {wake['kind']} ask ({wake['reason']}); "
        f"explain issue {wake['issue_id']}",
    )


def _lead_idle_stalls(reader: Reader, now: datetime) -> list[Stall]:
    placeholders = ",".join("?" for _ in _LIVE_CELL_STATES)
    cells = reader.execute(
        "SELECT cell_id, project_key, session_id FROM project_cells "
        f"WHERE state IN ({placeholders}) AND session_id IS NOT NULL "
        "ORDER BY project_key, cell_id",
        _LIVE_CELL_STATES,
    ).fetchall()
    threshold_seconds = LEAD_IDLE_STALL_MINUTES * 60
    stalls: list[Stall] = []
    for cell in cells:
        session_id = str(cell["session_id"])
        cell_id = str(cell["cell_id"])
        if not seat_is_idle(reader, session_id):
            continue
        last_stop, previous_stop = _last_two_stops(reader, session_id)
        if last_stop is None:
            continue
        ask = _coordinator_ask(
            reader,
            cell_id=cell_id,
            session_id=session_id,
            previous_stop=previous_stop,
        )
        if ask is None:
            continue
        issue_id, what, asked_at, hint = ask
        since = max((last_stop, asked_at), key=lambda stamp: _parse_timestamp(stamp))
        age = _age_seconds(_parse_timestamp(since), now)
        if age <= threshold_seconds:
            continue
        stalls.append(
            Stall(
                trigger="lead_idle",
                identity=(
                    f"{cell['project_key']}/{issue_id} lead cell {cell_id} "
                    f"idle on {what}"
                ),
                since=since,
                age_seconds=age,
                hint=hint,
            )
        )
    return stalls


def _held_merge_stalls(reader: Reader, now: datetime) -> list[Stall]:
    threshold_seconds = REVIEW_WAIT_STALL_MINUTES * 60
    stalls: list[Stall] = []
    for held in held_settlements(reader):
        age = _age_seconds(_parse_timestamp(held["created_at"]), now)
        if age <= threshold_seconds:
            continue
        stalls.append(
            Stall(
                trigger="held_merge",
                identity=(
                    f"{held['project_key']}/{held['issue_id']} approved review "
                    f"{held['settlement_id']} held: {INTEGRATION_HEAD_RED_CODE} "
                    f"(merge {held['red_merge_sha'][:8]} on "
                    f"{held['repository']} {held['red_branch']})"
                ),
                since=held["created_at"],
                age_seconds=age,
                hint=INTEGRATION_HEAD_CLEAR_COMMAND.format(project=held["project_key"]),
            )
        )
    return stalls


def _integrity_check_stalls(reader: Reader, now: datetime) -> list[Stall]:
    """INFRA-616: a failed last run of the ``integrity-check`` job. A row
    settles ``exited`` with ``last_exit_status`` 1 on a non-``ok`` result
    (2 when the database could not be opened), or ``timed_out``."""

    row = reader.execute(
        "SELECT run_count, last_outcome, last_exit_status, last_finished_at "
        "FROM background_jobs WHERE name = ? AND last_finished_at IS NOT NULL "
        "AND ((last_outcome = 'exited' AND last_exit_status != 0) "
        "OR last_outcome = 'timed_out')",
        (INTEGRITY_CHECK_JOB_NAME,),
    ).fetchone()
    if row is None:
        return []
    outcome = (
        f"exited {row['last_exit_status']}"
        if row["last_outcome"] == "exited"
        else str(row["last_outcome"])
    )
    since = str(row["last_finished_at"])
    return [
        Stall(
            trigger="integrity_check_failed",
            identity=(
                f"{INTEGRITY_CHECK_JOB_NAME} run {row['run_count']} {outcome}: "
                "the full PRAGMA integrity_check did not pass"
            ),
            since=since,
            age_seconds=_age_seconds(_parse_timestamp(since), now),
            hint=(
                f"explain job {INTEGRITY_CHECK_JOB_NAME}; failing lines in "
                f"<state dir>/jobs/{INTEGRITY_CHECK_JOB_NAME}/output.log; "
                "clears when a later run exits 0"
            ),
        )
    ]


def build_stall_summary(reader: Reader, *, now: datetime | None = None) -> StallSummary:
    """Read-only: the five triggers, joined into one summary. Never
    writes, never creates a packet or a correction."""

    now = now or datetime.now(UTC)
    stalls = (
        *_review_wait_stalls(reader, now),
        *_ci_red_stalls(reader, now),
        *_lead_idle_stalls(reader, now),
        *_held_merge_stalls(reader, now),
        *_integrity_check_stalls(reader, now),
    )
    return StallSummary(generated_at=now.isoformat(), stalls=stalls)


def render_stalls(stalls: Sequence[Stall]) -> str:
    """Mirrors :func:`hermes_orchestrator.background_jobs.render_jobs`'s
    shape: a count header, one line per row."""

    lines = [f"Stalls ({len(stalls)})"]
    for stall in stalls:
        minutes = stall.age_seconds / 60
        lines.append(
            f"  [{stall.trigger}] {stall.identity} -- stalled {minutes:.0f}m "
            f"(since {stall.since}) -> {stall.hint}"
        )
    return "\n".join(lines)


def write_stall_summary(out_path: Path, summary: StallSummary) -> Path:
    """Atomic write: a ``.tmp`` sibling then ``Path.replace`` (exactly
    :func:`hermes_orchestrator.jobs_migration._write_config`'s pattern), so
    the Coordinator never observes a partial file. Rewriting the same
    summary produces a byte-identical file (sorted keys, no timestamps
    beyond ``generated_at``/the rows' own ``since``)."""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    document = json.dumps(summary.as_dict(), sort_keys=True) + "\n"
    temporary = out_path.with_suffix(out_path.suffix + ".tmp")
    temporary.write_text(document, encoding="utf-8")
    temporary.replace(out_path)
    return out_path


def run_stall_surface(
    *, db_path: Path, out_path: Path, now: datetime | None = None
) -> StallSummary:
    """The job's real run entry point: opens ``db_path`` strictly
    read-only (a ``mode=ro`` SQLite URI), computes the summary, writes it
    atomically to ``out_path``, and returns it."""

    now = now or datetime.now(UTC)
    uri = f"file:{db_path}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        summary = build_stall_summary(connection, now=now)
    finally:
        connection.close()
    write_stall_summary(out_path, summary)
    return summary


# --------------------------------------------------------------------
# CLI -- mirrors token_census.py's build_parser/run/main shape, so the
# launcher's ``stall-surface`` subcommand is the job's command.
# --------------------------------------------------------------------


def build_parser(*, add_help: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stall-surface",
        add_help=add_help,
        description=(
            "INFRA-578: surface a review wake waiting over "
            f"{REVIEW_WAIT_STALL_MINUTES}m, an integration head red over "
            f"{CI_RED_STALL_MINUTES}m, a lead seat idle over "
            f"{LEAD_IDLE_STALL_MINUTES}m on an ask for the Coordinator, or "
            f"an approved merge held over {REVIEW_WAIT_STALL_MINUTES}m, to "
            "a file the Coordinator watches and to board's Stalls section."
        ),
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="state db path, opened read-only (default: <state dir>/state.db)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help=(
            "summary output path (default: <state dir>/"
            f"{STALL_SUMMARY_RELATIVE_PATH.as_posix()})"
        ),
    )
    return parser


def run(args: argparse.Namespace) -> int:
    state_dir = args.state_dir if args.state_dir is not None else DEFAULT_STATE_DIR
    db_path = args.db if args.db is not None else state_dir / "state.db"
    out_path = (
        args.out if args.out is not None else state_dir / STALL_SUMMARY_RELATIVE_PATH
    )
    summary = run_stall_surface(db_path=db_path, out_path=out_path)
    print(render_stalls(summary.stalls))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help=f"state dir (default: {DEFAULT_STATE_DIR})",
    )
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
