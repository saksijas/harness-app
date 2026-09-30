"""Project-scoped Photon status and paged detail (INFRA-250).

Seeds a temp sqlite database directly through the same durable tables
the operations console reads -- ``project_cells``, ``admitted_issues``,
``subagent_packets``, ``reviews``, ``events`` -- and proves
``PhotonProjectStatus`` renders a compact ``summary`` that fits inside
one Watch-sized reply, a full ``detail`` report explicitly paginated
via ``photon_pages``, freshness markers for stale/unknown agent rows,
and the documented ``unavailable`` fallback for the not-yet-deployed
INFRA-253 work graph -- never leaking a phone number or any other
long digit run.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.config import PolicyConfig, ProjectConfig, Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.remote.photon import REPLY_MAX_LENGTH
from hermes_orchestrator.remote.photon_status import PhotonProjectStatus

_REPLY_MAX_LENGTH = 300

PROJECT = "demo"
OTHER_PROJECT = "other"
NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=UTC)
_LONG_DIGIT_RUN = re.compile(r"[0-9]{10,}")


@pytest.fixture
def database(tmp_path: Path):
    opened = Database.open(tmp_path / "state.db")
    yield opened
    opened.close()


def _project_config(tmp_path: Path) -> ProjectConfig:
    return ProjectConfig(
        linear_team="infrastructure",
        repo_path=tmp_path / "repo",
        integration_branch="main",
        github_repo="owner/demo",
    )


def _settings(tmp_path: Path, *, max_slices: int | None = None) -> Settings:
    policy = (
        PolicyConfig()
        if max_slices is None
        else PolicyConfig.model_validate({"throughput": {"max_slices": max_slices}})
    )
    return Settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            PROJECT: _project_config(tmp_path),
            OTHER_PROJECT: _project_config(tmp_path),
        },
        policy=policy,
    )


def _seed(database: Database, *, stale_cell: bool = False) -> None:
    fresh_updated_at = "2026-09-07T11:50:00+00:00"
    stale_updated_at = "2026-08-01T00:00:00+00:00"
    dev_updated_at = stale_updated_at if stale_cell else fresh_updated_at
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "cell-development-1",
                PROJECT,
                "active",
                "max-c",
                "sess-development-abcdef",
                "development",
                "2026-09-01T00:00:00+00:00",
                dev_updated_at,
            ),
        )
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "cell-harness-1",
                PROJECT,
                "active",
                None,
                None,
                "harness",
                "2026-09-01T00:00:00+00:00",
                fresh_updated_at,
            ),
        )
        for issue_id, state, priority in (
            ("INFRA-1", "in_development", 2),
            ("INFRA-2", "queued", 3),
            ("INFRA-3", "blocked", 1),
            ("INFRA-4", "done", 4),
        ):
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, priority, "
                "state) VALUES (?, ?, ?, ?)",
                (issue_id, PROJECT, priority, state),
            )
        connection.execute(
            "INSERT INTO subagent_packets("
            "packet_id, issue_id, project_key, cell_id, session_id, "
            "generation, model_tier, effort, allowed_files_json, worktree, "
            "depends_on_json, red_test, verification_json, invariants, "
            "resource_note, state, created_at, updated_at) VALUES ("
            "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "packet-abcdef12",
                "INFRA-1",
                PROJECT,
                "cell-development-1",
                "sess-packet-abcdef",
                1,
                "sonnet",
                "medium",
                "[]",
                "/worktrees/infra-1",
                "[]",
                "test_infra_1",
                "[]",
                "none",
                "small",
                "reserved",
                "2026-09-07T11:00:00+00:00",
                "2026-09-07T11:00:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO reviews("
            "review_id, project_key, issue_id, event_id, repository, branch, "
            "pr_number, reviewed_sha, state, merge_sha, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "review-1",
                PROJECT,
                "INFRA-1",
                "event-1",
                "owner/demo",
                "infra-1-branch",
                42,
                "deadbeef",
                "merged",
                "cafef00d",
                "2026-09-07T10:00:00+00:00",
                "2026-09-07T10:30:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO events(event_id, occurred_at, event_type, "
            "aggregate_type, aggregate_id, actor, payload_json) VALUES "
            "(?, ?, ?, ?, ?, ?, ?)",
            (
                "event-1",
                "2026-09-07T10:30:00+00:00",
                "review_merged",
                "issue",
                "INFRA-1",
                "orchestrator",
                "{}",
            ),
        )


def _status(
    database: Database, tmp_path: Path, *, max_slices: int | None = None
) -> PhotonProjectStatus:
    return PhotonProjectStatus(
        database,
        settings=_settings(tmp_path, max_slices=max_slices),
        now=lambda: NOW,
    )


# --- summary -----------------------------------------------------------------


def test_summary_fits_a_watch_reply_and_covers_every_section(
    database: Database, tmp_path: Path
) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    text = status.summary(PROJECT, None)

    assert len(text) <= REPLY_MAX_LENGTH
    assert "agents" in text
    assert "work" in text
    assert "blockers" in text
    assert "reviews" in text
    assert "outcomes" in text
    assert not _LONG_DIGIT_RUN.search(text)


def _pause(
    database: Database,
    *,
    reason: str = "wind-down",
    actor: str = "operator",
    project: str = PROJECT,
) -> None:
    """The durable pause row every read surface reads (INFRA-410)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, paused_at) "
            "VALUES (?, ?, ?, ?)",
            (project, reason, actor, "2026-09-07T11:59:00+00:00"),
        )


def _resume(database: Database, *, project: str = PROJECT) -> None:
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM project_pauses WHERE project_key = ?", (project,)
        )


def test_summary_names_the_pause_instead_of_reading_as_ordinary_idle(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-410: the one reply an operator reads FIRST states the hold.

    Before this, a paused project's summary differed from an idle one by
    exactly ``eligible=1 -> eligible=0`` -- what a capacity- or
    dependency-blocked project shows -- while the blockers line stayed
    byte-identical at "N blocked/paused", whose "paused" counts ISSUE
    states and so read as "no pause".
    """

    _seed(database)
    status = _status(database, tmp_path)
    _pause(database)

    text = status.summary(PROJECT, None)

    assert "blockers: paused (wind-down" in text
    assert "requested by operator" in text
    assert "blocked/paused" not in text
    assert "eligible=" not in text
    assert "graph paused" in text
    assert len(text) <= REPLY_MAX_LENGTH


def test_summary_of_a_paused_project_fits_a_watch_reply_with_a_long_reason(
    database: Database, tmp_path: Path
) -> None:
    """The reason is unbounded operator free text; the reply is not."""

    _seed(database)
    status = _status(database, tmp_path)
    _pause(database, reason="w" * 1000)

    text = status.summary(PROJECT, None)

    assert len(text) <= REPLY_MAX_LENGTH
    assert "blockers: paused (www" in text
    assert "requested by operator" in text  # the requester survives the elision


def test_no_output_leaks_a_long_digit_run_for_a_paused_project(
    database: Database, tmp_path: Path
) -> None:
    """The pause reason reaches summary, blockers detail (via
    ``next_action``) and the graph's ``wait_reason``; none may carry a
    phone number or any other run of 10+ digits."""

    _seed(database)
    status = _status(database, tmp_path)
    _pause(database, reason="hold 123456789012 until Monday")

    combined = "\n".join(
        status.detail(PROJECT, topic, 1)
        for topic in ("agents", "work", "blockers", "reviews", "outcomes")
    )
    combined += status.summary(PROJECT, None)

    assert "123456789012" not in combined
    assert not _LONG_DIGIT_RUN.search(combined)


def test_a_pause_reason_with_a_forbidden_term_does_not_blank_the_reply(
    database: Database, tmp_path: Path
) -> None:
    """Critique MAJOR-1: the reason is operator free text, and the
    gateway screens the WHOLE reply against ``FORBIDDEN_VALUE_TERMS`` --
    one ordinary word ("credential") would otherwise replace every
    status reply for the whole duration of the pause. The reason alone
    is withheld; the reply still states the pause, its requester and its
    instant."""

    from hermes_orchestrator.remote.photon import _screen_and_truncate

    _seed(database)
    status = _status(database, tmp_path)
    _pause(database, reason="rotating the credential")

    summary = _screen_and_truncate(status.summary(PROJECT, None), "ok")
    detail = _screen_and_truncate(status.detail(PROJECT, "blockers", 1), "ok")

    for reply in (summary, detail):
        assert reply.code == "ok", reply.text
        assert "credential" not in reply.text
        assert "withheld" in reply.text  # the diagnostic, not a blank reply
    # The summary loses only the reason: the pause, its requester and its
    # instant survive.
    assert "blockers: paused (withheld, requested by operator" in summary.text
    # The detail's composed next_action is withheld whole, but the reply
    # still names the pause as the blocker.
    assert "- next_action: withheld" in detail.text
    assert "- blocker: project_paused" in detail.text


def test_resume_restores_the_unpaused_summary_byte_for_byte(
    database: Database, tmp_path: Path
) -> None:
    _seed(database)
    status = _status(database, tmp_path)
    before = status.summary(PROJECT, None)

    _pause(database)
    paused = status.summary(PROJECT, None)
    _resume(database)

    assert paused != before
    assert status.summary(PROJECT, None) == before


def test_summary_narrowed_to_one_topic(database: Database, tmp_path: Path) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    text = status.summary(PROJECT, "reviews")

    assert text.startswith("reviews")
    assert "agents" not in text
    assert len(text) <= REPLY_MAX_LENGTH


def test_summary_marks_a_stale_cell(database: Database, tmp_path: Path) -> None:
    _seed(database, stale_cell=True)
    status = _status(database, tmp_path)

    text = status.detail(PROJECT, "agents", 1)

    assert "[stale]" in text


def test_summary_marks_a_cell_with_no_session_unknown(
    database: Database, tmp_path: Path
) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    text = status.detail(PROJECT, "agents", 1)

    assert "[unknown]" in text  # the harness cell has no session_id


def test_summary_unknown_project_raises_key_error(
    database: Database, tmp_path: Path
) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    with pytest.raises(KeyError):
        status.summary("not-configured", None)


# --- detail --------------------------------------------------------------


def _all_pages(status: PhotonProjectStatus, project: str, topic: str | None) -> str:
    pages = []
    page = 1
    while True:
        text = status.detail(project, topic, page)
        if text.startswith("No page "):
            break
        pages.append(text)
        page += 1
    return "\n".join(pages)


def test_detail_all_topics_reports_every_section(
    database: Database, tmp_path: Path
) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    text = _all_pages(status, PROJECT, None)

    assert "agents as of" in text
    assert "work as of" in text
    assert "blockers as of" in text
    assert "reviews as of" in text
    assert "outcomes as of" in text


def test_detail_agents_lists_cells_and_reserved_packets(
    database: Database, tmp_path: Path
) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    text = status.detail(PROJECT, "agents", 1)

    assert "development" in text
    assert "harness" in text
    assert "packet-a" in text  # session/packet ids are shown 8 chars short
    assert "INFRA-1" in text
    assert "sonnet" in text


def test_detail_work_lists_issues_by_state_with_priority(
    database: Database, tmp_path: Path
) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    text = status.detail(PROJECT, "work", 1)

    assert "INFRA-1" in text
    assert "priority=2" in text
    assert "INFRA-3" in text


def test_detail_work_graph_is_available_and_reports_the_configured_cap(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-358 correction 34ca2cd4 P2: the REAL graph snapshot.

    This reporting path used to call ``graph_snapshot(graph, now=…)``
    -- the wrong signature entirely -- so every report caught the
    ``TypeError`` and rendered "unavailable (not deployed)" while the
    graph implementation was present. It now calls the deployed API
    with the SAME authoritative configured limit the Scheduler selects
    under, and reports cap, occupancy, headroom and eligibility.
    """

    _seed(database)
    status = _status(database, tmp_path, max_slices=1)

    text = status.detail(PROJECT, "work", 1)

    assert "work graph: unavailable" not in text
    assert "slots=" in text
    # ``max_slices=1`` is the configured cap, resolved from Settings.
    assert "/1 " in text
    assert "headroom=" in text


def test_detail_work_graph_matches_the_scheduler_under_the_same_settings(
    database: Database, tmp_path: Path
) -> None:
    """The report and the Scheduler read one snapshot rule."""

    from hermes_orchestrator.execution_occupancy import configured_slot_limit
    from hermes_orchestrator.scheduler import graph_snapshot

    _seed(database)
    settings = _settings(tmp_path, max_slices=1)
    status = PhotonProjectStatus(database, settings=settings, now=lambda: NOW)

    limit = configured_slot_limit(settings, PROJECT)
    graph, selection = graph_snapshot(
        database, PROJECT, now=NOW, slot_limit=limit
    )
    occupied = len(graph.occupied_execution_slots)

    text = status.detail(PROJECT, "work", 1)

    assert f"slots={occupied}/{graph.execution_slot_limit}" in text
    assert f"headroom={max(0, graph.execution_slot_limit - occupied)}" in text
    assert f"ready={len(graph.ready)}" in text
    assert f"eligible={len(selection.selected)}" in text


def test_detail_blockers_reports_blocked_issue(
    database: Database, tmp_path: Path
) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    text = status.detail(PROJECT, "blockers", 1)

    assert "INFRA-3" in text
    assert "blocked" in text


def test_detail_reviews_reports_pr_and_merge_fate(
    database: Database, tmp_path: Path
) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    text = status.detail(PROJECT, "reviews", 1)

    assert "pr#42" in text
    assert "merged" in text


def test_detail_outcomes_falls_back_to_events_when_no_control_operations(
    database: Database, tmp_path: Path
) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    text = status.detail(PROJECT, "outcomes", 1)

    assert "review_merged" in text


def test_detail_page_beyond_range_yields_no_page_text(
    database: Database, tmp_path: Path
) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    text = status.detail(PROJECT, "reviews", 999)

    assert text.startswith("No page 999; ")


def test_detail_empty_project_renders_empty_sections_not_errors(
    database: Database, tmp_path: Path
) -> None:
    status = _status(database, tmp_path)

    text = _all_pages(status, OTHER_PROJECT, None)

    assert "no active development/harness cells" in text
    assert "no admitted issues" in text
    assert "no blocked/paused issues" in text
    assert "no reviews" in text
    assert "no recent outcomes" in text


def test_no_output_leaks_a_long_digit_run(database: Database, tmp_path: Path) -> None:
    _seed(database)
    status = _status(database, tmp_path)

    combined = "\n".join(
        status.detail(PROJECT, topic, 1)
        for topic in ("agents", "work", "blockers", "reviews", "outcomes")
    )
    combined += status.summary(PROJECT, None)

    assert not _LONG_DIGIT_RUN.search(combined)


def test_detail_outcomes_lists_operator_instruction_lifecycle(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-250: received / delivered / disposition are acknowledged
    separately in the outcomes detail, never with the instruction text."""

    from hermes_orchestrator.control_operations import ControlOperations
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.lead_wakes import LeadTerminalWakes
    from hermes_orchestrator.remote.orchestrator_instructions import (
        OrchestratorConsumer,
        OrchestratorInstructions,
        ProjectContext,
    )

    _seed(database)
    events = EventStore(database)
    instructions = OrchestratorInstructions(
        database,
        events=events,
        control=ControlOperations(database, events=events),
        wakes=LeadTerminalWakes(database=database, events=events),
    )
    context = ProjectContext(
        project_key=PROJECT,
        cell_id="cell-dev",
        session_id="11111111-1111-4111-8111-111111111111",
        profile_alias="max-c",
    )
    secret_text = "Please rebase the wiring branch"
    import hashlib

    receipt = instructions.receive(
        instruction=secret_text,
        instruction_sha256=hashlib.sha256(secret_text.encode()).hexdigest(),
        photon_message_id="msg-1",
        consumer=OrchestratorConsumer(
            session_name="orch-main", resume_binding=None, workspace_marker=None
        ),
        context=context,
    )
    status = _status(database, tmp_path)
    text = status.detail(PROJECT, "outcomes", 1)
    assert "instructions: 1 recent" in text
    assert receipt.operation_id[:8] in text
    assert "delivery=pending" in text
    assert "disposition=none" in text
    assert secret_text not in text


def _seed_role_evidence(database: Database) -> None:
    """A fully adopted implementer, a missing merger -- exercising both
    the "identity matches" and the "no ready merger channel" paths."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "cell-roles-demo",
                PROJECT,
                "active",
                "max-a",
                "sess-roles-demo",
                "development",
                "2026-09-07T09:00:00+00:00",
                "2026-09-07T09:00:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "wb-roles-demo",
                "cell-roles-demo",
                1,
                "sess-roles-demo",
                "max-a",
                "active",
                "2026-09-07T09:00:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, "
            "profile_alias, workspace_uuid, surface_uuid, generation, "
            "state, created_at, updated_at, lane_role) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "sb-roles-demo",
                "lead",
                PROJECT,
                "cell-roles-demo",
                "sess-roles-demo",
                "max-a",
                "ws-roles-demo",
                "sf-roles-demo",
                1,
                "active",
                "2026-09-07T09:00:00+00:00",
                "2026-09-07T09:00:00+00:00",
                "development",
            ),
        )
        canonical = json.dumps(
            {
                "schema": 1,
                "package_id": "project-implementer-v1",
                "role": "implementer",
                "binding": {
                    "runtime": "claude-code",
                    "model": "fable",
                    "provider": None,
                },
            },
            sort_keys=True,
        )
        connection.execute(
            "INSERT INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "hash-roles-demo",
                "project-implementer-v1",
                "implementer",
                canonical,
                "2026-09-07T09:00:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES (?, ?, ?, ?)",
            ("cell-roles-demo", 1, "hash-roles-demo", "2026-09-07T09:00:00+00:00"),
        )


def test_roles_summary_reports_adopted_missing_and_drift(
    database: Database, tmp_path: Path
) -> None:
    _seed_role_evidence(database)
    status = _status(database, tmp_path)

    text = status.summary(PROJECT, "roles")

    assert text.startswith("roles as of ")
    assert "adopted 1" in text
    assert "missing 1" in text
    assert "drift 0" in text
    assert len(text) <= _REPLY_MAX_LENGTH


def test_roles_detail_lists_status_and_reason_per_role(
    database: Database, tmp_path: Path
) -> None:
    _seed_role_evidence(database)
    status = _status(database, tmp_path)

    text = status.detail(PROJECT, "roles", 1)

    assert "development implementer: adopted" in text
    assert "merger merger: missing (no ready merger channel)" in text
    assert "sess-role" not in text  # never the full session id
    assert "sessroles" not in text


def test_roles_topic_never_shows_the_global_orchestrator_lane(
    database: Database, tmp_path: Path
) -> None:
    """Each project's roles view is scoped to its own lanes -- the
    single global orchestrator role belongs to no one project."""

    _seed_role_evidence(database)
    status = _status(database, tmp_path)

    text = status.detail(PROJECT, "roles", 1)

    assert "orchestrator" not in text


def _seed_topology_invalid_receipt(
    database: Database, *, diagnostics: str = "unknown project 'ghost-project'"
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, state, created_at, "
            "updated_at"
            ") VALUES ('op-topology', 1, 'config.topology_invalid', "
            "?, 'cell-1', 'sess-1', 'dedup-topology', ?, 'published', "
            "'2026-09-07T09:00:00+00:00', '2026-09-07T09:00:00+00:00')",
            (
                PROJECT,
                json.dumps(
                    {"diagnostics": diagnostics, "fallback": "legacy_defaults"}
                ),
            ),
        )


def test_roles_topic_shows_topology_invalid_from_the_durable_receipt(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-254: the roles topic must lead with the invalid-topology
    phrase whenever a durable ``config.topology_invalid`` receipt is
    still published -- the durable receipt is the source of truth,
    consulted ahead of ``Settings.topology_error``."""

    _seed_role_evidence(database)
    _seed_topology_invalid_receipt(database)
    status = _status(database, tmp_path)

    summary_text = status.summary(PROJECT, "roles")
    detail_text = status.detail(PROJECT, "roles", 1)

    expected = (
        "topology invalid (legacy defaults in effect): "
        "unknown project 'ghost-project'"
    )
    assert expected in summary_text
    assert expected in detail_text


def test_roles_topic_falls_back_to_settings_topology_error_without_a_receipt(
    database: Database, tmp_path: Path
) -> None:
    """No durable receipt yet (e.g. an older deployment) still
    surfaces the invalid-topology phrase from ``Settings.topology_error``
    directly."""

    _seed_role_evidence(database)
    settings = _settings(tmp_path).model_copy(
        update={"topology_error": "missing required role kind: implementer"}
    )
    status = PhotonProjectStatus(database, settings=settings, now=lambda: NOW)

    summary_text = status.summary(PROJECT, "roles")
    detail_text = status.detail(PROJECT, "roles", 1)

    expected = (
        "topology invalid (legacy defaults in effect): "
        "missing required role kind: implementer"
    )
    assert expected in summary_text
    assert expected in detail_text


def test_roles_topic_omits_topology_invalid_when_absent(
    database: Database, tmp_path: Path
) -> None:
    """A valid topology (no receipt, no ``topology_error``) never
    shows the invalid-topology phrase."""

    _seed_role_evidence(database)
    status = _status(database, tmp_path)

    summary_text = status.summary(PROJECT, "roles")
    detail_text = status.detail(PROJECT, "roles", 1)

    assert "topology invalid" not in summary_text
    assert "topology invalid" not in detail_text


def test_roles_topic_tolerates_a_database_missing_the_reconciled_tables(
    tmp_path: Path,
) -> None:
    """A read-only connection opened before the role reconciliation
    tables exist must degrade to "no desired roles", never raise."""

    import sqlite3

    class _RawConnection:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self._connection = connection

        def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
            return self._connection.execute(sql, parameters)

    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row

    status = PhotonProjectStatus(
        _RawConnection(raw), settings=_settings(tmp_path), now=lambda: NOW
    )

    summary_text = status.summary(PROJECT, "roles")
    detail_text = status.detail(PROJECT, "roles", 1)

    assert "adopted 0" in summary_text
    assert "no desired roles" in detail_text
    raw.close()


def test_the_pause_sentence_never_exceeds_its_budget() -> None:
    """Critique MINOR-2: the reason's remaining room has a floor of 8, so
    a compacted prefix that already fills the budget (an unparseable
    ``paused_at``) pushed the composed line past ``_PAUSE_CORE_MAX`` --
    the budget the summary's other core lines were sized against. Before
    the clamp this case composed 80 characters against a budget of 72."""

    from hermes_orchestrator.project_pauses import ProjectPause
    from hermes_orchestrator.remote.photon_status import (
        _PAUSE_CORE_MAX,
        _pause_core,
    )

    line = _pause_core(
        ProjectPause(
            project_key=PROJECT,
            reason="hold",
            actor="a" * 200,
            paused_at="not-a-timestamp-at-all-really-long-value-here",
        )
    )

    assert len(line) <= _PAUSE_CORE_MAX
