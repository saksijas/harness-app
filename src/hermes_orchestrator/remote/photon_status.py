"""Project-scoped Photon status with explicit drill-down (INFRA-250).

``PhotonProjectStatus`` is the read-only service behind the Photon
gateway's ``status PROJECT [topic]`` and ``detail PROJECT [topic]
[page]`` commands. It renders exactly the same canonical, durable state
the operations console reads -- ``admitted_issues``, ``project_cells``,
``worker_bindings``, ``subagent_packets``, ``reviews``, and ``events``
-- never a parallel in-memory model, and every reply still passes back
through the gateway's own ``_screen_and_truncate`` guard. ``summary``
renders a compact render that aims to fit inside one Watch-sized reply
(300 characters) without relying on that truncation; ``detail`` renders
a full, unabridged multi-line report, paginated explicitly via
:mod:`hermes_orchestrator.remote.photon_pages` so a long report is
never silently dropped the way a plain ``status`` reply is.

The INFRA-253 work graph (``project_work_graph`` / ``scheduler.
graph_snapshot``) does not exist on every deployed branch yet: it is
imported lazily and any failure to import or query it renders the
documented ``unavailable`` line rather than omitting the section or
raising.

Freshness is explicit throughout: ``detail`` states the snapshot moment
on every section's own header (``as of HH:MM:SSZ``), ``summary`` states
it once for the whole render, and any item whose own recency cannot be
established is marked ``stale`` or ``unknown`` rather than presented as
current. Ids, states, counts and timestamps are what this module
renders -- no path, token or phone number. INFRA-410 added its ONE
free-text field, a project pause's operator-authored ``reason`` (and
with it the composed ``next_action``/``blocker``/``wait=`` that carry
it), and every such field passes through :func:`_masked`: any run of
10+ digits is replaced, any text naming a
:data:`FORBIDDEN_VALUE_TERMS` term is withheld whole, and the pause
sentence is bounded by :data:`_PAUSE_CORE_MAX`.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from hermes_orchestrator import project_driver
from hermes_orchestrator.config import Settings
from hermes_orchestrator.dashboard_sources import resolve_desired_topology
from hermes_orchestrator.db import Database
from hermes_orchestrator.execution_occupancy import (
    SlotLimitResolver,
    configured_slot_limit,
)
from hermes_orchestrator.project_pauses import ProjectPause, read_pause
from hermes_orchestrator.remote.photon_pages import page_of
from hermes_orchestrator.remote.views import FORBIDDEN_VALUE_TERMS
from hermes_orchestrator.role_reconcile import RoleDrift, reconcile_roles

# A cell's ``updated_at`` older than this, relative to the snapshot
# moment, is rendered ``stale`` rather than presented as current.
_STALE_AFTER = timedelta(minutes=15)

_TOPICS: tuple[str, ...] = (
    "agents",
    "work",
    "blockers",
    "outcomes",
    "reviews",
    "roles",
)

_LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")
_BLOCKED_ISSUE_STATES = ("blocked", "paused")


def _fmt_ts(moment: datetime) -> str:
    return moment.strftime("%H:%M:%SZ")


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _short_ts(value: str | None) -> str:
    """The time-of-day portion of a stored timestamp, for a compact line."""

    parsed = _parse_ts(value)
    if parsed is None:
        return str(value) if value else "unknown"
    return _fmt_ts(parsed)


def _short(value: object, length: int = 8) -> str:
    text = str(value) if value is not None else ""
    return text[:length] if text else "unknown"


#: This module renders only ids, states, counts and timestamps, and
#: bounds every id with :func:`_short`, which is why no reply has ever
#: carried a run of 10+ digits (a phone number, a token). INFRA-410 gave
#: it its first operator-authored free text -- a pause's ``reason``,
#: reaching ``batch_status.next_action`` and the graph's ``wait_reason``
#: as well -- so that text is masked the same guarantee before render.
_LONG_DIGIT_RUN = re.compile(r"[0-9]{10,}")

#: Whole-line budget for the pause sentence in the one-reply summary,
#: which must leave the other six core lines inside ``REPLY_MAX_LENGTH``.
_PAUSE_CORE_MAX = 72


#: What one screened free-text FIELD becomes. INFRA-425 (critique
#: MAJOR-1): the gateway screens the WHOLE reply against
#: :data:`FORBIDDEN_VALUE_TERMS` and replaces all of it on any hit, so an
#: ordinary pause reason ("rotating the credential") would otherwise
#: blank every status reply for the duration of the pause. The same
#: screen runs here, per field, so at most that field is lost and the
#: pause, its requester and its instant still reach the operator. The
#: gateway's whole-reply guard still runs afterwards -- this narrows what
#: can trip it, it does not bypass it. The console shows the full text.
_WITHHELD = "withheld"


def _masked(value: object) -> str:
    """One free-text field, with any run of 10+ digits replaced, and
    withheld WHOLE when it names a term the gateway forbids."""

    text = _LONG_DIGIT_RUN.sub("#", str(value))
    lowered = text.lower()
    if any(term in lowered for term in FORBIDDEN_VALUE_TERMS):
        return _WITHHELD
    return text


def _screened(value: object, length: int) -> str:
    """Free text masked and then bounded exactly as an id is bounded."""

    return _short(_masked(value), length)


def _pause_core(pause: ProjectPause) -> str:
    """:meth:`ProjectPause.describe`'s one wording, bounded for one reply.

    The pause is the answer to "what is blocking this project", so the
    summary states it instead of counting rows that do not hold it. Only
    the fields are compacted -- the timestamp to its time of day like
    every other core line, the reason masked and elided to whatever the
    bounded line can still spend -- so a Watch reply and the console read
    the same sentence about the same durable row.
    """

    compact = replace(
        pause,
        actor=_screened(pause.actor, 24),
        paused_at=_screened(_short_ts(pause.paused_at), 24),
        reason="",
    )
    room = max(_PAUSE_CORE_MAX - len(compact.describe()), 8)
    line = replace(compact, reason=_screened(pause.reason, room)).describe()
    # Critique MINOR-2: the floor of 8 above means the composed line can
    # still exceed the budget when the compacted prefix already fills it
    # (an unparseable ``paused_at``); the budget is what the summary's
    # other core lines were sized against, so it is final.
    return line[:_PAUSE_CORE_MAX]


@dataclass(frozen=True)
class _GraphSnapshot:
    """A best-effort, tolerant view of the (possibly absent) work graph."""

    available: bool
    ready: int = 0
    eligible: int = 0
    running: int = 0
    blocked: int = 0
    eligible_ids: tuple[str, ...] = ()
    wait_reason: str | None = None
    #: INFRA-358 correction 34ca2cd4 P2: the SAME authoritative
    #: configured cap, Builder execution occupancy and remaining
    #: headroom the Scheduler selects under, so this report and the
    #: dispatch owner can never disagree.
    slot_cap: int = 0
    occupied: int = 0
    headroom: int = 0



def _roles_trailer(row: RoleDrift) -> str:
    """``<session8 gen n>`` when there is live evidence to show, else the
    reason text -- never a full session id, package hash, or path."""

    observed = row.observed or {}
    session_id = observed.get("session_id")
    generation = observed.get("generation")
    session_short = _short(session_id) if session_id else None
    if session_short and generation is not None:
        return f"{session_short} gen {generation}"
    if session_short:
        return session_short
    if generation is not None:
        return f"gen {generation}"
    return row.reason

class PhotonProjectStatus:
    """Project-scoped status and paged detail over durable read tables."""

    def __init__(
        self,
        database: Database,
        *,
        settings: Settings,
        now: Callable[[], datetime],
    ) -> None:
        self._database = database
        self._settings = settings
        self._now = now
        # INFRA-358 correction 362ca8b2 P2: this remote read reports the
        # SAME authoritative configured limit each project's dispatch
        # owner enforces, resolved once from these settings.
        self._slot_limits: SlotLimitResolver = (
            lambda project_key: configured_slot_limit(settings, project_key)
        )

    # -- public API ---------------------------------------------------

    def summary(self, project: str, topic: str | None) -> str:
        """A compact status render aimed at fitting one Watch reply.

        ``topic`` narrows the render to exactly one section, stated
        with its own freshness header; ``None`` renders one shared
        freshness header followed by one short line per section, in a
        fixed order.
        """

        self._require_known(project)
        moment = self._now()
        if topic is not None:
            core = self._section_core(project, topic, moment)
            return f"{topic} as of {_fmt_ts(moment)}: {core}"
        lines = [f"{project} as of {_fmt_ts(moment)}"]
        lines.extend(
            f"{name}: {self._section_core(project, name, moment)}"
            for name in _TOPICS
        )
        return "\n".join(lines)

    def detail(self, project: str, topic: str | None, page: int) -> str:
        """A full multi-line report, paginated to the requested page.

        ``topic`` narrows the report to exactly one section; ``None``
        renders every section. Pages are 1-indexed; a page beyond the
        rendered range yields ``photon_pages.page_of``'s own
        not-found text rather than raising.
        """

        self._require_known(project)
        moment = self._now()
        if topic is not None:
            text = self._section_detail(project, topic, moment)
        else:
            text = "\n\n".join(
                self._section_detail(project, name, moment) for name in _TOPICS
            )
        return page_of(text, page)

    # -- section dispatch ----------------------------------------------

    def _require_known(self, project: str) -> None:
        if project not in self._settings.projects:
            raise KeyError(project)

    def _section_core(self, project: str, topic: str, moment: datetime) -> str:
        if topic == "agents":
            return self._core_agents(project, moment)
        if topic == "work":
            return self._core_work(project, moment)
        if topic == "blockers":
            return self._core_blockers(project, moment)
        if topic == "reviews":
            return self._core_reviews(project, moment)
        if topic == "outcomes":
            return self._core_outcomes(project, moment)
        if topic == "roles":
            return self._core_roles(project, moment)
        raise KeyError(topic)

    def _section_detail(self, project: str, topic: str, moment: datetime) -> str:
        if topic == "agents":
            return self._agents_detail(project, moment)
        if topic == "work":
            return self._work_detail(project, moment)
        if topic == "blockers":
            return self._blockers_detail(project, moment)
        if topic == "reviews":
            return self._reviews_detail(project, moment)
        if topic == "outcomes":
            return self._outcomes_detail(project, moment)
        if topic == "roles":
            return self._roles_detail(project, moment)
        raise KeyError(topic)

    # -- agents: active cells + reserved packets ------------------------

    def _cell_rows(self, project: str) -> list[sqlite3.Row]:
        placeholders = ", ".join("?" for _ in _LIVE_CELL_STATES)
        return self._database.execute(
            "SELECT cell_id, lane_role, profile_alias, session_id, state, "
            "updated_at FROM project_cells WHERE project_key = ? "
            f"AND state IN ({placeholders}) ORDER BY lane_role, cell_id",
            (project, *_LIVE_CELL_STATES),
        ).fetchall()

    def _reserved_packet_rows(self, project: str) -> list[sqlite3.Row]:
        return self._database.execute(
            "SELECT packet_id, issue_id, model_tier, session_id, worktree, "
            "state FROM subagent_packets WHERE project_key = ? "
            "AND state = 'reserved' ORDER BY updated_at DESC",
            (project,),
        ).fetchall()

    def _cell_marker(self, row: sqlite3.Row, moment: datetime) -> str:
        if not row["session_id"]:
            return "unknown"
        updated = _parse_ts(row["updated_at"])
        if updated is not None and moment - updated > _STALE_AFTER:
            return "stale"
        return ""

    def _core_agents(self, project: str, moment: datetime) -> str:
        cells = self._cell_rows(project)
        packets = self._reserved_packet_rows(project)
        markers = [self._cell_marker(row, moment) for row in cells]
        stale_count = sum(1 for marker in markers if marker == "stale")
        unknown_count = sum(1 for marker in markers if marker == "unknown")
        qualifiers = []
        if stale_count:
            qualifiers.append(f"{stale_count} stale")
        if unknown_count:
            qualifiers.append(f"{unknown_count} unknown")
        qualifier_text = f" ({', '.join(qualifiers)})" if qualifiers else ""
        return f"{len(cells)} cell(s){qualifier_text}, {len(packets)} packet(s)"

    def _agents_detail(self, project: str, moment: datetime) -> str:
        lines = [f"agents as of {_fmt_ts(moment)}:"]
        cells = self._cell_rows(project)
        if not cells:
            lines.append("- no active development/harness cells")
        for row in cells:
            marker = self._cell_marker(row, moment)
            suffix = f" [{marker}]" if marker else ""
            lines.append(
                f"- {row['lane_role']} cell={_short(row['cell_id'])} "
                f"profile={row['profile_alias'] or '-'} "
                f"session={_short(row['session_id'])} state={row['state']}"
                f"{suffix}"
            )
        packets = self._reserved_packet_rows(project)
        if packets:
            lines.append("reserved packets:")
            for row in packets:
                lines.append(
                    f"- packet={_short(row['packet_id'])} issue={row['issue_id']} "
                    f"tier={row['model_tier']} session={_short(row['session_id'])} "
                    f"worktree={row['worktree']}"
                )
        return "\n".join(lines)

    # -- work: admitted issues + the INFRA-253 graph (when available) ---

    def _admitted_issue_rows(self, project: str) -> list[sqlite3.Row]:
        return self._database.execute(
            "SELECT issue_id, state, priority FROM admitted_issues "
            "WHERE project_key = ? ORDER BY state, priority, issue_id",
            (project,),
        ).fetchall()

    def _graph_snapshot(self, project: str, moment: datetime) -> _GraphSnapshot:
        """The REAL deployed graph snapshot for one project.

        INFRA-358 correction 34ca2cd4 P2: this used to call
        ``graph_snapshot(graph, now=moment)`` -- the wrong signature
        entirely -- so every report caught the ``TypeError`` and
        rendered "work graph: unavailable (not deployed)" while the
        implementation was present. It now calls the deployed API,
        ``scheduler.graph_snapshot(database, project_key, now=…,
        slot_limit=…)``, with the SAME authoritative configured limit
        the Scheduler selects under and the dispatch owner re-proves at
        commit time, and reports the resulting cap, occupancy, headroom
        and eligibility.

        A genuinely absent work graph (a branch without INFRA-253's
        migration, so ``work_nodes``/``work_edges`` do not exist) still
        renders as unavailable rather than raising.
        """

        try:
            from hermes_orchestrator.scheduler import graph_snapshot
        except ImportError:
            return _GraphSnapshot(available=False)
        try:
            slot_limit = self._slot_limits(project)
            graph, selection = graph_snapshot(
                self._database,
                project,
                now=moment,
                slot_limit=slot_limit,
            )
            eligible = tuple(str(node) for node in selection.selected)
            occupied = len(graph.occupied_execution_slots)
            return _GraphSnapshot(
                available=True,
                ready=len(graph.ready),
                eligible=len(eligible),
                running=len(graph.running),
                blocked=len(graph.blocked),
                eligible_ids=eligible,
                wait_reason=selection.wait_reason,
                slot_cap=graph.execution_slot_limit,
                occupied=occupied,
                headroom=max(0, graph.execution_slot_limit - occupied),
            )
        except (sqlite3.OperationalError, AttributeError, TypeError, ValueError):
            return _GraphSnapshot(available=False)

    @staticmethod
    def _graph_detail_line(snapshot: _GraphSnapshot) -> str:
        if not snapshot.available:
            return "work graph: unavailable (not deployed)"
        eligible_ids = ", ".join(snapshot.eligible_ids) or "none"
        line = (
            f"work graph: ready={snapshot.ready} eligible={snapshot.eligible} "
            f"running={snapshot.running} blocked={snapshot.blocked} "
            f"slots={snapshot.occupied}/{snapshot.slot_cap} "
            f"headroom={snapshot.headroom} "
            f"eligible=[{eligible_ids}]"
        )
        if snapshot.wait_reason:
            line += f" wait={_masked(snapshot.wait_reason)}"
        return line

    @staticmethod
    def _graph_core(snapshot: _GraphSnapshot) -> str:
        if not snapshot.available:
            return "graph n/a"
        return (
            f"graph ready={snapshot.ready} eligible={snapshot.eligible} "
            f"running={snapshot.running}"
        )

    def _core_work(self, project: str, moment: datetime) -> str:
        rows = self._admitted_issue_rows(project)
        if read_pause(self._database, project) is not None:
            # INFRA-410: a paused project's graph offers nothing because
            # it is held, not because it is out of capacity, and
            # "eligible=0" beside an unchanged blockers count is exactly
            # what an ordinary capacity block prints.
            return f"{len(rows)} admitted; graph paused"
        snapshot = self._graph_snapshot(project, moment)
        return f"{len(rows)} admitted; {self._graph_core(snapshot)}"

    def _work_detail(self, project: str, moment: datetime) -> str:
        lines = [f"work as of {_fmt_ts(moment)}:"]
        rows = self._admitted_issue_rows(project)
        if not rows:
            lines.append("- no admitted issues")
        for row in rows:
            lines.append(
                f"- {row['issue_id']} state={row['state']} priority={row['priority']}"
            )
        snapshot = self._graph_snapshot(project, moment)
        lines.append(self._graph_detail_line(snapshot))
        return "\n".join(lines)

    # -- blockers: batch status + blocked issues + pending decisions ----

    def _blocked_issue_rows(self, project: str) -> list[sqlite3.Row]:
        placeholders = ", ".join("?" for _ in _BLOCKED_ISSUE_STATES)
        return self._database.execute(
            "SELECT issue_id, state FROM admitted_issues WHERE project_key = ? "
            f"AND state IN ({placeholders}) ORDER BY issue_id",
            (project, *_BLOCKED_ISSUE_STATES),
        ).fetchall()

    def _pending_decision_rows(self, project: str) -> list[sqlite3.Row]:
        try:
            return self._database.execute(
                "SELECT decision_id, issue_id FROM operator_decisions "
                "WHERE project_key = ? AND status = 'pending' "
                "ORDER BY recorded_at",
                (project,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []

    def _core_blockers(self, project: str, moment: datetime) -> str:
        # INFRA-410: one read of the same durable row every other surface
        # reads, on the caller's own connection. A held project's blocker
        # is the pause, not the blocked/paused ISSUE states this line
        # counts -- whose literal word "paused" otherwise reads as "no
        # pause" on the one reply an operator sees first.
        pause = read_pause(self._database, project)
        if pause is not None:
            return _pause_core(pause)
        blocked_rows = self._blocked_issue_rows(project)
        decisions = self._pending_decision_rows(project)
        return f"{len(blocked_rows)} blocked/paused, {len(decisions)} pending"

    def _blockers_detail(self, project: str, moment: datetime) -> str:
        status = project_driver.batch_status(
            self._database,
            project,
            now=moment,
            slot_limit=self._slot_limits(project),
        )
        lines = [f"blockers as of {_fmt_ts(moment)}:"]
        lines.append(f"- next_action: {_masked(status.next_action)}")
        lines.append(f"- blocker: {_masked(status.blocker or 'none')}")
        blocked_rows = self._blocked_issue_rows(project)
        if blocked_rows:
            for row in blocked_rows:
                lines.append(f"- {row['issue_id']}: {row['state']}")
        else:
            lines.append("- no blocked/paused issues")
        decisions = self._pending_decision_rows(project)
        if decisions:
            lines.append("pending operator decisions:")
            for row in decisions:
                lines.append(
                    f"- decision={_short(row['decision_id'])} issue={row['issue_id']}"
                )
        return "\n".join(lines)

    # -- reviews: candidate/PR/merge fate --------------------------------

    def _review_rows(self, project: str) -> list[sqlite3.Row]:
        return self._database.execute(
            "SELECT issue_id, state, pr_number, merge_sha FROM reviews "
            "WHERE project_key = ? ORDER BY updated_at DESC",
            (project,),
        ).fetchall()

    def _core_reviews(self, project: str, moment: datetime) -> str:
        rows = self._review_rows(project)
        if not rows:
            return "0"
        latest = rows[0]
        return (
            f"{len(rows)}; latest {latest['issue_id']} "
            f"pr#{latest['pr_number']} {latest['state']}"
        )

    def _reviews_detail(self, project: str, moment: datetime) -> str:
        lines = [f"reviews as of {_fmt_ts(moment)}:"]
        rows = self._review_rows(project)
        if not rows:
            lines.append("- no reviews")
        for row in rows:
            fate = f"merged {_short(row['merge_sha'])}" if row["merge_sha"] else "-"
            lines.append(
                f"- {row['issue_id']} pr#{row['pr_number']} state={row['state']} "
                f"merge={fate}"
            )
        return "\n".join(lines)

    # -- outcomes: recent terminal events for the project's issues -------

    def _outcome_rows(self, project: str) -> list[sqlite3.Row]:
        try:
            rows = self._database.execute(
                "SELECT kind AS event_type, updated_at AS occurred_at, "
                "operation_id AS aggregate_id FROM control_operations "
                "WHERE project_key = ? "
                "AND kind IN ('review.settled', 'merge.activated') "
                "ORDER BY updated_at DESC LIMIT 5",
                (project,),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        if rows:
            return rows
        # Fall back to the general event log, joined through
        # ``admitted_issues`` since ``events`` itself carries no
        # project key -- only ``aggregate_type = 'issue'`` events are
        # attributable to a project this way.
        return self._database.execute(
            "SELECT events.event_type AS event_type, "
            "events.occurred_at AS occurred_at, "
            "events.aggregate_id AS aggregate_id FROM events "
            "JOIN admitted_issues ON admitted_issues.issue_id = events.aggregate_id "
            "WHERE events.aggregate_type = 'issue' "
            "AND admitted_issues.project_key = ? "
            "ORDER BY events.occurred_at DESC, events.sequence DESC LIMIT 5",
            (project,),
        ).fetchall()

    def _core_outcomes(self, project: str, moment: datetime) -> str:
        rows = self._outcome_rows(project)
        if not rows:
            return "none"
        latest = rows[0]
        return f"latest {latest['event_type']} {_short_ts(latest['occurred_at'])}"

    def _outcomes_detail(self, project: str, moment: datetime) -> str:
        lines = [f"outcomes as of {_fmt_ts(moment)}:"]
        rows = self._outcome_rows(project)
        if not rows:
            lines.append("- no recent outcomes")
        for row in rows:
            lines.append(
                f"- {row['event_type']} at {row['occurred_at']} "
                f"({_short(row['aggregate_id'])})"
            )
        lines.extend(self._instruction_lines(project))
        return "\n".join(lines)

    def _instruction_lines(self, project: str) -> list[str]:
        """INFRA-250: received / delivered / disposition of the project's
        operator instructions, each acknowledged separately -- never the
        instruction text, only ids, states and timestamps."""

        try:
            rows = self._database.execute(
                "SELECT operation_id, state, result_json, created_at "
                "FROM control_operations WHERE kind = 'operator.instruction' "
                "AND project_key = ? ORDER BY created_at DESC LIMIT 5",
                (project,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        if not rows:
            return ["instructions: none"]
        lines = [f"instructions: {len(rows)} recent"]
        for row in rows:
            try:
                result = json.loads(str(row["result_json"]))
            except (TypeError, ValueError):
                result = {}
            operation_id = str(row["operation_id"])
            wake = self._database.execute(
                "SELECT state FROM lead_terminal_wakes WHERE turn_key = ? "
                "AND kind = 'operator_instruction'",
                (f"operator-instruction:{operation_id}",),
            ).fetchone()
            delivery = (
                "delivered"
                if wake is not None and str(wake["state"]) == "delivered"
                else "pending"
            )
            disposition = result.get("disposition") or "none"
            lines.append(
                f"- {_short(operation_id)} received {row['created_at']} "
                f"delivery={delivery} disposition={disposition}"
            )
        return lines

    def _topology_invalid_diagnostics(self) -> str | None:
        """The durable INFRA-254 ``config.topology_invalid`` receipt's
        diagnostics, when one is still published, else
        ``Settings.topology_error`` -- the durable receipt is the
        source of truth the Merger correction wants surfaced, and the
        setting is a tolerant fallback for a database that predates
        this receipt (or was read via a connection missing the
        control_operations table)."""

        try:
            row = self._database.execute(
                "SELECT result_json FROM control_operations "
                "WHERE kind = 'config.topology_invalid' "
                "AND state = 'published' "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        except Exception:
            row = None
        if row is not None:
            try:
                result = json.loads(str(row["result_json"]))
            except (TypeError, ValueError):
                result = {}
            diagnostics = result.get("diagnostics")
            if diagnostics:
                return str(diagnostics)
        return self._settings.topology_error

    def _roles_for(self, project: str, moment: datetime) -> tuple[RoleDrift, ...]:
        """This project's own desired roles (development/harness/merger
        lanes) -- never the global orchestrator lane, which belongs to
        no single project's status view. Tolerates any failure to
        resolve the topology or reconcile it, returning no rows rather
        than raising, exactly like every other section here degrades
        against a database missing its durable tables."""

        scope_keys = list(self._settings.projects)
        topology, _source = resolve_desired_topology(self._settings, scope_keys)
        try:
            view = reconcile_roles(
                self._database, topology, project_keys=scope_keys, now=moment
            )
        except Exception:
            return ()
        return tuple(role for role in view.roles if role.project_key == project)
    def _core_roles(self, project: str, moment: datetime) -> str:
        rows = self._roles_for(project, moment)
        counts = Counter(row.status for row in rows)
        text = (
            f"adopted {counts.get('adopted', 0)}, "
            f"missing {counts.get('missing', 0)}, "
            f"drift {counts.get('drift', 0)}"
        )
        stale = counts.get("stale", 0)
        if stale:
            text += f", stale {stale}"
        diagnostics = self._topology_invalid_diagnostics()
        if diagnostics:
            text = (
                f"topology invalid (legacy defaults in effect): "
                f"{diagnostics}; {text}"
            )
        return text
    def _roles_detail(self, project: str, moment: datetime) -> str:
        lines = [f"roles as of {_fmt_ts(moment)}:"]
        diagnostics = self._topology_invalid_diagnostics()
        if diagnostics:
            lines.append(
                f"- topology invalid (legacy defaults in effect): "
                f"{diagnostics}"
            )
        rows = self._roles_for(project, moment)
        if not rows:
            lines.append("- no desired roles")
        for row in rows:
            lines.append(
                f"- {row.lane_role} {row.role}: {row.status} "
                f"({_roles_trailer(row)})"
            )
        return "\n".join(lines)
