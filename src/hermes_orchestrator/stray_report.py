"""Daily stray-inventory report (INFRA-558 slice 3): worktrees, top-level
directories and worktree leases that look abandoned, for an operator to
look at -- never for this module to act on.

REPORT ONLY. Nothing here deletes, moves, reclaims or writes anything --
not a worktree, not a file, not a database row, except the daemon
tick's own delivery bookkeeping: the one notice row it raises (see
:func:`_record_stray_report`), the harness withdrawal of an earlier
day's notice, and one gate line per day under ``state_dir`` (see
:data:`EMISSIONS_RELATIVE_PATH`): INFRA-386's ``WorktreeCustodian``/
``_reclaim_untracked_worktrees`` (``cli.py``) already own the mutating
untracked-worktree sweep, narrowly scoped to durably NOMINATED
candidates (see that function's own docstring on why the nomination
gate stays). This report is deliberately wider -- every registered
worktree, every top-level directory, every live lease -- because it
only ever prints what it finds and records that it found it.

Three sections, three independent, best-effort reads:

(a) ``stray_worktrees`` -- every worktree ``git worktree list
    --porcelain`` registers for a managed project's ``repo_path`` that
    is neither one of the project's own known checkouts (the main
    checkout, ``lead_worktree``, the Reviewer's checkout, or anything
    under the runtime's ``state_dir``) -- reusing
    :func:`hermes_orchestrator.worktrees.protected_worktree_paths` and
    :func:`hermes_orchestrator.worktrees._untracked_sweep_excluded`,
    the SAME exclusion predicate the untracked sweep and its own
    operator report already agree on, so this report cannot name a
    path as "stray" that the sweep machinery treats as protected
    infrastructure -- NOR sits under any harness-managed root (see
    below), so this report cannot name a path as "stray" that
    ``checkout_guard`` treats as a legitimate place to create one.

(b) ``stray_directories`` -- top-level directories directly under
    ``home`` and under ``work_root`` (``home / "Work"`` by default,
    both injectable -- see :func:`build_stray_report`) that are
    neither dotdirs (tool/account furniture: ``.claude``, ``.aws``,
    ``.ssh``, ...), nor a harness-managed root, nor on the small,
    explicit, documented :data:`STATIC_ALLOWED_TOP_LEVEL_DIRS`
    allowlist below, nor the harness's own layout root (see
    :data:`HARNESS_ROOT_NAME`). Files are never inspected -- only
    directories.

    Correction 1b6bfb08 packet 6: (a) and (b) both ask
    :func:`hermes_orchestrator.managed_roots.managed_layout_roots` /
    :func:`~hermes_orchestrator.managed_roots.in_layout` what "in
    layout" means -- the SAME helper ``checkout_guard`` asks, so the
    guard (what an agent may create) and this report (what looks
    abandoned) cannot disagree about it.

(c) ``stale_leases`` -- ``worktree_leases`` rows in a LIVE state
    (:data:`hermes_orchestrator.worktrees.LIVE_LEASE_STATES`) whose
    ``admitted_issues`` row has reached a TERMINAL state
    (:data:`hermes_orchestrator.project_driver.TERMINAL_ISSUE_STATES` --
    ``done``/``cancelled``; a merged pull request that has cleared its
    project's acceptance gate is exactly what moves an issue to
    ``done``, so "merged" is covered the same way "Done" is, with no
    second signal to query), read with one ``mode=ro`` SQLite
    connection -- the same read-only pattern ``explain``/``board``/
    ``dashboard`` already use (see ``cli.py``). Nothing here ever opens
    the live database for write.

Delivery (correction 1b6bfb08 packet 5): the daemon's per-tick entry
point, :func:`stray_report_tick`, delivers a non-empty report through
the SAME operator/Coordinator decision inbox
``identity_notice.notice_duplicate_identities`` (INFRA-406 S3) and
``stored_login_drift.notice_identity_changes`` (INFRA-456) already use
for a daemon-raised, informational-only notice: one
``operator_decisions`` row, non-gating, laneless (see
:data:`STRAY_REPORT_CATEGORY`). That search is recorded here rather
than only in the candidate notes: grepped for how the daemon already
reaches a human or the Coordinator (``coordinator_actions.py`` --
ties a notification to a specific piece of work's own lane, wrong
shape for a report about the runtime's own layout; ``control_operations
.py`` -- versioned lifecycle events addressed to one waiting lead
through the dedicated control channel, also the wrong shape; the
``operator_decisions``/``decision_inbox`` global inbox, which
``identity_notice.py`` and ``stored_login_drift.py`` already use for
exactly this laneless, informational, daemon-raised shape -- that is
the one reused here).

The daily cadence is durable, not in-memory, and keyed on the UTC
calendar DATE (critique S4-S6): every due tick -- findings or not --
appends one line to ``state_dir/stray-report/emissions.jsonl``
(:data:`EMISSIONS_RELATIVE_PATH`), and :func:`stray_report_tick` reads
that file's last ``at`` back with the very reader
``token_cost.token_cost_tick`` gates its own trend file on
(``token_cost._last_snapshot_at``). A tick is due exactly when that
last ``at`` falls on an earlier UTC date than now, so a report raised
at 00:05 is not followed by a second one at 23:50 the same day, a
restart re-fires nothing, and a clean day is scanned once, not on
every tick. An empty report is a gate-only marker line: it raises no
notice. When a due tick runs, any still-pending notice from an earlier
day is withdrawn (``OperatorDecisions.withdraw_request``, the same
self-answer ``stored_login_drift`` uses) -- today's scan supersedes it.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from hermes_orchestrator.config import ProjectConfig, Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.decision_inbox import raised_event
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.managed_roots import (
    in_layout,
    live_lease_paths,
    managed_layout_roots,
)
from hermes_orchestrator.operator_decisions import (
    URGENCY_LOW,
    DecisionOption,
    DecisionRefused,
    DecisionRequest,
    OperatorDecisions,
)
from hermes_orchestrator.project_driver import TERMINAL_ISSUE_STATES
from hermes_orchestrator.token_cost import _last_snapshot_at
from hermes_orchestrator.worktrees import (
    LIVE_LEASE_STATES,
    _untracked_sweep_excluded,
    post_merge_ab_checkouts,
    protected_worktree_paths,
)

#: A small, explicit, DOCUMENTED allowlist of top-level directory names
#: that are never a managed checkout but are also never a stray one --
#: ordinary macOS/user-account furniture this report should never flag.
#: Deliberately short: anything else genuinely unrecognized under
#: ``home``/``work_root`` is exactly what this section exists to
#: surface, so growing this list should be a conscious, reviewed
#: decision, not a default. Kept as directory NAMES (not paths) since
#: it is compared against both ``home`` and ``work_root``.
#:
#: Correction 1b6bfb08 packet 6: dotdirs (``.claude``, ``.aws``,
#: ``.ssh``, ...) used to be named here one by one; they are now
#: skipped as a class (see :func:`_stray_directories_under`), so only
#: ordinary, non-dot user folders remain on this list.
STATIC_ALLOWED_TOP_LEVEL_DIRS: frozenset[str] = frozenset(
    {
        "Applications",
        "Desktop",
        "Documents",
        "Downloads",
        "Library",
        "Movies",
        "Music",
        "Pictures",
        "Public",
    }
)

#: The harness's own layout root -- ``~/Work/harness`` by default -- is
#: always allowed directly under ``work_root``, regardless of whether
#: any configured project's :attr:`~hermes_orchestrator.config.
#: ProjectConfig.worktree_root` derives it through
#: :func:`~hermes_orchestrator.managed_roots.managed_layout_roots`.
#: Every project on this host may have no ``worktree_root`` configured
#: (Part 5's relocation under it is an operator step, not this
#: candidate's), in which case nothing in config names this directory
#: at all even though it already holds real managed content (scratch
#: worktrees, this very report's own checkout). It is the harness's
#: own convention, never one project's managed checkout, so it cannot
#: be derived from project config -- it is named here instead, exactly
#: as deliberately as :data:`STATIC_ALLOWED_TOP_LEVEL_DIRS`.
HARNESS_ROOT_NAME = "harness"

#: The durable daily gate (critique S4-S6): one JSON line per due tick,
#: under ``settings.state_dir`` -- the same shape, and the same reader,
#: as ``token_cost.TREND_RELATIVE_PATH``. The tick runs far more often
#: than daily; it is due only when this file's last ``at`` is on an
#: earlier UTC date than now.
EMISSIONS_RELATIVE_PATH = Path("stray-report") / "emissions.jsonl"

#: The decision category this module's notice is raised under. Listed
#: in both
#: :data:`~hermes_orchestrator.operator_decisions.NON_GATING_DECISION_CATEGORIES`
#: (a pending row of it holds no work anywhere -- it names no real
#: issue) and
#: :data:`~hermes_orchestrator.operator_decisions.LANELESS_DECISION_CATEGORIES`
#: (its ``cell_id``/``session_id`` name the maintenance tick, not a
#: live turn, so resolving it wakes nothing), the same treatment
#: ``identity_notice``'s ``credential_identity_duplicate`` gets.
STRAY_REPORT_CATEGORY = "stray_report"

#: The inbox coordinates of a notice that belongs to no issue: it is
#: about the runtime's own layout, not about a piece of work.
NOTICE_ISSUE_ID = "stray-report"
NOTICE_PROJECT_KEY = "hermes"
NOTICE_CELL_ID = "daemon"
NOTICE_SESSION_ID = "stray-report-maintenance"


class WorktreeListPort(Protocol):
    """The one git read this module needs -- never a mutation."""

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]: ...


@dataclass(frozen=True, slots=True)
class StrayWorktree:
    project_key: str
    path: str

    def as_dict(self) -> dict[str, Any]:
        return {"project_key": self.project_key, "path": self.path}


@dataclass(frozen=True, slots=True)
class StrayDirectory:
    base: str  # "home" or "work"
    path: str

    def as_dict(self) -> dict[str, Any]:
        return {"base": self.base, "path": self.path}


@dataclass(frozen=True, slots=True)
class StaleLease:
    lease_id: str
    project_key: str
    issue_id: str
    path: str
    lease_state: str
    issue_state: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "path": self.path,
            "lease_state": self.lease_state,
            "issue_state": self.issue_state,
        }


@dataclass(frozen=True, slots=True)
class StrayReport:
    at: str
    stray_worktrees: tuple[StrayWorktree, ...] = field(default_factory=tuple)
    stray_directories: tuple[StrayDirectory, ...] = field(default_factory=tuple)
    stale_leases: tuple[StaleLease, ...] = field(default_factory=tuple)

    @property
    def has_findings(self) -> bool:
        return bool(
            self.stray_worktrees or self.stray_directories or self.stale_leases
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "stray_worktrees": [item.as_dict() for item in self.stray_worktrees],
            "stray_directories": [
                item.as_dict() for item in self.stray_directories
            ],
            "stale_leases": [item.as_dict() for item in self.stale_leases],
        }

    def render(self) -> str:
        lines = [f"stray report {self.at}"]
        if not self.has_findings:
            lines.append("  nothing to report")
            return "\n".join(lines)
        if self.stray_worktrees:
            lines.append("  stray worktrees (outside every managed root):")
            for item in self.stray_worktrees:
                lines.append(f"    {item.project_key}: {item.path}")
        if self.stray_directories:
            lines.append("  unknown top-level directories:")
            for item in self.stray_directories:
                lines.append(f"    ({item.base}) {item.path}")
        if self.stale_leases:
            lines.append("  active leases on terminal issues:")
            for item in self.stale_leases:
                lines.append(
                    f"    {item.project_key}/{item.issue_id} "
                    f"lease={item.lease_id} lease_state={item.lease_state} "
                    f"issue_state={item.issue_state} path={item.path}"
                )
        return "\n".join(lines)


def _stray_directories_under(
    base: Path,
    *,
    base_label: str,
    roots: tuple[Path, ...],
    extra_allowed: frozenset[str],
) -> tuple[StrayDirectory, ...]:
    if not base.is_dir():
        return ()
    allowed = STATIC_ALLOWED_TOP_LEVEL_DIRS | extra_allowed
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return ()
    found: list[StrayDirectory] = []
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        if entry.name.startswith("."):
            continue  # dotdirs: tool/account furniture, never a stray
        if entry.name in allowed:
            continue
        if in_layout(entry, roots):
            continue
        found.append(StrayDirectory(base=base_label, path=str(entry)))
    return tuple(found)


def _stray_worktrees_for_project(
    project_key: str,
    project: ProjectConfig,
    *,
    git: WorktreeListPort,
    settings: Settings,
    roots: tuple[Path, ...],
) -> tuple[StrayWorktree, ...]:
    if not (project.repo_path / ".git").exists() and not project.repo_path.exists():
        return ()
    try:
        registered = git.worktree_list(project.repo_path)
    except Exception:
        return ()
    if not registered:
        return ()
    protected = protected_worktree_paths(
        repo_path=project.repo_path,
        lead_cwd=project.lead_cwd,
        review_cwd=project.review_lane_cwd,
        main_worktree=Path(registered[0]),
        state_dir=settings.state_dir,
        post_merge_ab_checkouts=post_merge_ab_checkouts(settings.projects),
    )
    found: list[StrayWorktree] = []
    for raw_path in registered:
        if _untracked_sweep_excluded(raw_path, protected=protected) is not None:
            continue
        if in_layout(Path(raw_path), roots):
            continue
        found.append(StrayWorktree(project_key=project_key, path=raw_path))
    return tuple(found)


def _stale_leases(connection: sqlite3.Connection) -> tuple[StaleLease, ...]:
    live_placeholders = ",".join("?" for _ in LIVE_LEASE_STATES)
    terminal_placeholders = ",".join("?" for _ in TERMINAL_ISSUE_STATES)
    try:
        rows = connection.execute(
            "SELECT wl.lease_id AS lease_id, wl.project_key AS project_key, "
            "wl.issue_id AS issue_id, wl.path AS path, wl.state AS lease_state, "
            "ai.state AS issue_state "
            "FROM worktree_leases wl "
            "JOIN admitted_issues ai "
            "  ON ai.project_key = wl.project_key AND ai.issue_id = wl.issue_id "
            f"WHERE wl.state IN ({live_placeholders}) "
            f"  AND ai.state IN ({terminal_placeholders}) "
            "ORDER BY wl.project_key ASC, wl.issue_id ASC",
            (*sorted(LIVE_LEASE_STATES), *sorted(TERMINAL_ISSUE_STATES)),
        ).fetchall()
    except sqlite3.Error:
        # A database that does not (yet) have these tables, or whose
        # shape has moved on, reports an empty section rather than
        # crashing the whole report -- this is one of three
        # independent sections (see the module docstring).
        return ()
    return tuple(
        StaleLease(
            lease_id=str(row["lease_id"]),
            project_key=str(row["project_key"]),
            issue_id=str(row["issue_id"]),
            path=str(row["path"]),
            lease_state=str(row["lease_state"]),
            issue_state=str(row["issue_state"]),
        )
        for row in rows
    )


def build_stray_report(
    settings: Settings,
    *,
    now: datetime | None = None,
    git: WorktreeListPort | None = None,
    home: Path | None = None,
    work_root: Path | None = None,
    connection: sqlite3.Connection | None = None,
    extra_allowed_dirs: frozenset[str] = frozenset(),
) -> StrayReport:
    """Compose the three read-only sections into one :class:`StrayReport`.

    ``home``/``work_root`` are injectable (the module docstring's (b)
    default is ``home = Path.home()``, ``work_root = home / "Work"``)
    so tests never touch a real ``$HOME``. ``git`` defaults to a real
    :class:`hermes_orchestrator.git.WorktreeGit` (a subprocess ``git``
    reader) lazily, so importing this module never requires git to be
    importable ahead of time. ``connection`` is an already-open SQLite
    connection (the caller owns opening it ``mode=ro`` and closing it
    -- see ``cli.py``'s ``_stray_report``); ``None`` skips section (c)
    entirely rather than opening anything itself, keeping this
    function's own contract exactly "never opens the database" for
    every caller that has no state database to hand it (e.g. a unit
    test of sections (a)/(b) alone).

    Sections (a) and (b) both ask the ONE shared
    :func:`~hermes_orchestrator.managed_roots.managed_layout_roots`
    what "in layout" means -- computed once here and passed to both,
    so the two sections (and ``checkout_guard``, which asks the same
    helper) cannot disagree about which paths are harness-managed.
    """

    moment = now or datetime.now(UTC)
    resolved_home = home if home is not None else Path.home()
    resolved_work_root = (
        work_root if work_root is not None else resolved_home / "Work"
    )
    # A legacy ``<repo>-issue-<ID>`` lane is in layout exactly while a
    # live lease holds it (critique M1): the leased checkouts join the
    # roots, so a leased lane is never "unknown" and an unleased one is.
    # A lease on a TERMINAL issue is still reported, by section (c).
    leased: tuple[Path, ...] = ()
    if connection is not None:
        try:
            leased = live_lease_paths(connection)
        except sqlite3.Error:
            leased = ()
    roots = managed_layout_roots(settings, leased_paths=leased)

    if git is None:
        from hermes_orchestrator.git import WorktreeGit

        git = WorktreeGit()

    stray_worktrees: list[StrayWorktree] = []
    for project_key, project in settings.projects.items():
        stray_worktrees.extend(
            _stray_worktrees_for_project(
                project_key, project, git=git, settings=settings, roots=roots
            )
        )

    # ``work_root`` (``~/Work`` by default) is itself a KNOWN location
    # when it sits directly under ``home`` -- the home-level scan must
    # never flag it, or every fixture/host with the default layout
    # reports its own configured work root as unknown on every run.
    home_extra_allowed = extra_allowed_dirs
    try:
        work_root_rel = resolved_work_root.resolve().relative_to(
            resolved_home.resolve()
        )
    except (OSError, ValueError):
        work_root_rel = None
    if work_root_rel is not None and len(work_root_rel.parts) == 1:
        home_extra_allowed = extra_allowed_dirs | {work_root_rel.parts[0]}

    # The harness's own layout root is always allowed under work_root
    # (see :data:`HARNESS_ROOT_NAME`), whether or not any project's
    # config derives it.
    work_extra_allowed = extra_allowed_dirs | {HARNESS_ROOT_NAME}

    stray_directories = _stray_directories_under(
        resolved_home,
        base_label="home",
        roots=roots,
        extra_allowed=home_extra_allowed,
    ) + _stray_directories_under(
        resolved_work_root,
        base_label="work",
        roots=roots,
        extra_allowed=work_extra_allowed,
    )

    stale_leases = () if connection is None else _stale_leases(connection)

    return StrayReport(
        at=moment.isoformat(timespec="seconds"),
        stray_worktrees=tuple(stray_worktrees),
        stray_directories=stray_directories,
        stale_leases=stale_leases,
    )


def _utc_day(moment: datetime) -> str:
    return moment.astimezone(UTC).date().isoformat()


def _request_key(day: str) -> str:
    return f"{STRAY_REPORT_CATEGORY}:{day}"


def _request_for(report: StrayReport, *, day: str) -> DecisionRequest:
    """The one notice shape a non-empty :class:`StrayReport` raises --
    see the module docstring's "Delivery" section for the surface
    search."""

    facts: list[str] = []
    if report.stray_worktrees:
        facts.append(
            "stray worktrees (outside every harness-managed root): "
            + "; ".join(
                f"{item.project_key}: {item.path}"
                for item in report.stray_worktrees
            )
        )
    if report.stray_directories:
        facts.append(
            "unknown top-level directories: "
            + "; ".join(
                f"({item.base}) {item.path}" for item in report.stray_directories
            )
        )
    if report.stale_leases:
        facts.append(
            "active leases on terminal issues: "
            + "; ".join(
                f"{item.project_key}/{item.issue_id} lease={item.lease_id} "
                f"path={item.path}"
                for item in report.stale_leases
            )
        )
    counts = (
        f"{len(report.stray_worktrees)} stray worktree(s), "
        f"{len(report.stray_directories)} unknown top-level directory(ies), "
        f"{len(report.stale_leases)} active lease(s) on a terminal issue"
    )
    return DecisionRequest(
        issue_id=NOTICE_ISSUE_ID,
        project_key=NOTICE_PROJECT_KEY,
        cell_id=NOTICE_CELL_ID,
        session_id=NOTICE_SESSION_ID,
        requesting_role="daemon",
        question=(
            f"The daily stray-inventory scan ({report.at}) found {counts}. "
            "Nothing was moved, reclaimed or deleted -- report only. Worth "
            "a look?"
        ),
        authority_reason=(
            "reclaiming a worktree, a checkout or a lease is an operator "
            "action; this scan only ever reads and reports"
        ),
        facts=tuple(facts),
        options=(
            DecisionOption(
                label="Reviewed: no action needed right now",
                tradeoffs=(
                    "the items stay exactly as they are until the next "
                    "day's report or a deliberate cleanup"
                ),
            ),
            DecisionOption(
                label="Will investigate / clean up",
                tradeoffs=(
                    "run `stray-report --json` any time for the current, "
                    "on-demand list; `worktree-cleanup` reclaims a lease "
                    "safely once it is genuinely done"
                ),
            ),
        ),
        recommendation=(
            "Run `stray-report --json` for the full current list; "
            "`worktree-cleanup` reclaims a lease safely once it is "
            "genuinely done"
        ),
        delay_impact=(
            "nothing is paused: this notice gates no dispatch, candidate "
            "submit or launch"
        ),
        paused_scope="nothing",
        urgency=URGENCY_LOW,
        category=STRAY_REPORT_CATEGORY,
        # Scoped to the UTC day: a duplicate raise on the same day (a
        # crash between the raise and the gate line) returns the SAME
        # pending row instead of minting a second one.
        request_key=_request_key(day),
    )


def _last_emitted_at(state_dir: Path) -> datetime | None:
    """The ``at`` of the last due tick's gate line
    (:data:`EMISSIONS_RELATIVE_PATH`), read by ``token_cost``'s own
    ``_last_snapshot_at`` -- ``None`` (read as "due") when the file is
    absent, empty or unreadable, never an error."""

    return _last_snapshot_at(state_dir / EMISSIONS_RELATIVE_PATH)


def _record_emission(
    state_dir: Path, report: StrayReport, *, decision_id: str | None
) -> None:
    """Append this due tick's gate line: when it ran, what it found,
    and which notice (if any) it raised. Written on EVERY due tick --
    a clean day included -- so the gate is the tick itself, not the
    notice (critique S5)."""

    path = state_dir / EMISSIONS_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "at": report.at,
        "stray_worktrees": len(report.stray_worktrees),
        "stray_directories": len(report.stray_directories),
        "stale_leases": len(report.stale_leases),
        "decision_id": decision_id,
    }
    with path.open("a") as handle:
        handle.write(json.dumps(line) + "\n")


def _withdraw_earlier_notices(
    database: Database, decisions: OperatorDecisions, *, day: str
) -> None:
    """Withdraw every still-pending stray-report notice from an earlier
    day: today's scan supersedes it (critique S6). Uses the harness's
    one self-answer, ``OperatorDecisions.withdraw_request`` -- the same
    path ``stored_login_drift`` takes -- so the row reads ``rejected``
    by actor ``harness``, never as the operator's word."""

    today = _request_key(day)
    try:
        rows = database.execute(
            "SELECT request_key FROM operator_decisions "
            "WHERE category = ? AND status = 'pending' AND request_key != ?",
            (STRAY_REPORT_CATEGORY, today),
        ).fetchall()
    except sqlite3.Error:
        return
    for row in rows:
        with suppress(sqlite3.Error, DecisionRefused):
            decisions.withdraw_request(
                request_key=str(row["request_key"]),
                category=STRAY_REPORT_CATEGORY,
                answer=f"superseded by the stray report of {day}",
            )


def _record_stray_report(
    database: Database,
    decisions: OperatorDecisions,
    report: StrayReport,
    *,
    day: str,
) -> str | None:
    """Deliver ``report`` through the operator/Coordinator decision
    inbox (see the module docstring's "Delivery" section) and return
    the notice's ``decision_id``. Never raises on its own account: a
    concurrent duplicate insert (:class:`sqlite3.IntegrityError`, two
    daemon processes racing the same day's ``request_key``) or a
    refused request
    (:class:`~hermes_orchestrator.operator_decisions.DecisionRefused`)
    is swallowed (``None``) exactly like every other best-effort
    maintenance step."""

    events = EventStore(database)
    request = _request_for(report, day=day)
    try:
        with database.transaction() as connection:
            decision, created = decisions.raise_request_in(connection, request)
            if created:
                events.append(connection, raised_event(decision))
    except (sqlite3.IntegrityError, DecisionRefused):
        return None
    return decision.decision_id


def stray_report_tick(
    *,
    settings: Settings,
    database: Database,
    now: datetime | None = None,
    git: WorktreeListPort | None = None,
    home: Path | None = None,
    work_root: Path | None = None,
    connection: sqlite3.Connection | None = None,
) -> StrayReport | None:
    """The daemon tick's own entry point: composed into
    ``_run_daemon``'s ``_maintenance()`` like ``child_reconciliation``
    (see ``cli.py``'s ``_daemon_stray_report_tick``
    and the ``stray_report_tick=`` wiring at the ``daemon`` command's
    ``_run_daemon(...)`` call site).

    Due once per UTC calendar date, from the durable gate file
    (:func:`_last_emitted_at`), so the cadence survives a daemon
    restart and never drifts across midnight (critique S4). A due tick
    withdraws any earlier day's pending notice, raises today's notice
    when the report has findings -- with ``now`` as the notice's own
    clock, so ``recorded_at`` never comes from the wall clock (critique
    M2) -- and then records the gate line whether or not it found
    anything (critique S5).

    Returns ``None`` when not yet due, and the freshly built
    :class:`StrayReport` otherwise (report only: nothing it names is
    touched).
    """

    moment = now or datetime.now(UTC)
    day = _utc_day(moment)
    last_at = _last_emitted_at(settings.state_dir)
    if last_at is not None and _utc_day(last_at) >= day:
        return None
    report = build_stray_report(
        settings,
        now=moment,
        git=git,
        home=home,
        work_root=work_root,
        connection=connection,
    )
    decisions = OperatorDecisions(database, now=lambda: moment)
    _withdraw_earlier_notices(database, decisions, day=day)
    decision_id = (
        _record_stray_report(database, decisions, report, day=day)
        if report.has_findings
        else None
    )
    _record_emission(settings.state_dir, report, decision_id=decision_id)
    return report
