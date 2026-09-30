"""INFRA-606 outcome 2: a child that stopped without reporting.

Every case drives the real hook entry points exactly as Claude Code runs
them: ``child-start`` / ``child-stop`` (SubagentStart / SubagentStop,
payload on stdin -> ``cli._child_event``) and the lead's Stop
(``intake-poll`` -> ``cli._intake_poll_decision``, the decision
``stop-callback`` also prints). All paths are ``tmp_path``.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hermes_orchestrator.child_report import (
    MARK_EVENT,
    SURFACED_EVENT,
    mark_returned_without_report,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from tests.test_cli import hook_invoke
from tests.test_lead_intake import SESSION, seed_active_cell

CHILD = "a1b2c3d4e5f6a7b8c"
BASH_TOOL_USE = "toolu_01PnpmInstallBackground"
BACKGROUND_ID = "bx7k2p9q1"


def _git(worktree: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(worktree), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _worktree(tmp_path: Path) -> Path:
    """A real git worktree with one commit and two uncommitted paths --
    what the 16:26 child left behind."""

    worktree = tmp_path / "wt-web"
    worktree.mkdir()
    _git(worktree, "init", "-q", "-b", "infra-606")
    _git(worktree, "config", "user.email", "t@example.invalid")
    _git(worktree, "config", "user.name", "t")
    (worktree / "package.json").write_text('{"name": "web"}\n')
    _git(worktree, "add", "package.json")
    _git(worktree, "commit", "-q", "-m", "base")
    (worktree / "package.json").write_text('{"name": "web", "deps": {}}\n')
    (worktree / "pnpm-lock.yaml").write_text("lockfileVersion: 9\n")
    return worktree


def _lines(*records: dict) -> str:
    return "".join(json.dumps(record) + "\n" for record in records)


class Scene:
    def __init__(self, tmp_path: Path) -> None:
        self.state_dir = tmp_path / "state"
        self.state_dir.mkdir(exist_ok=True)
        database = Database.open(self.state_dir / "state.db")
        try:
            seed_active_cell(database)
        finally:
            database.close()
        projects = tmp_path / "projects" / "-proj"
        projects.mkdir(parents=True)
        self.transcript = projects / f"{SESSION}.jsonl"
        self.transcript.write_text("")
        self.subagents = projects / SESSION / "subagents"
        self.subagents.mkdir(parents=True)
        self.child_transcript = self.subagents / f"agent-{CHILD}.jsonl"
        (self.subagents / f"agent-{CHILD}.meta.json").write_text(
            json.dumps(
                {
                    "agentType": "implementer-sonnet",
                    "description": "606 web install and test",
                    "toolUseId": "toolu_01AgentLaunch",
                }
            )
        )
        self.worktree = _worktree(tmp_path)
        self.base = ["--state-dir", str(self.state_dir)]

    def child_transcript_background_wait(self, *, notified: bool = False) -> None:
        """The 16:26 child: ``cd <wt> && pnpm install`` in the background,
        then a final turn that only says it is waiting."""

        records = [
            {
                "type": "assistant",
                "cwd": "/Users/lead/primary",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": BASH_TOOL_USE,
                            "name": "Bash",
                            "input": {
                                "command": f"cd {self.worktree} && pnpm install",
                                "description": "Install web dependencies",
                                "run_in_background": True,
                            },
                        }
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": BASH_TOOL_USE,
                            "content": "Command running in background with ID: "
                            f"{BACKGROUND_ID}. Output is being written to: /x",
                        }
                    ],
                },
                "toolUseResult": {"backgroundTaskId": BACKGROUND_ID},
            },
        ]
        if notified:
            records.append(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": (
                            "<task-notification><task-id>"
                            f"{BACKGROUND_ID}</task-id><status>completed"
                            "</status></task-notification>"
                        ),
                    },
                }
            )
        records.append(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "text",
                            "text": "Waiting for pnpm install to finish.",
                        }
                    ],
                },
            }
        )
        self.child_transcript.write_text(_lines(*records))

    def identity(self) -> dict[str, object]:
        return {
            "session_id": SESSION,
            "agent_id": CHILD,
            "transcript_path": str(self.transcript),
            "cwd": "/Users/lead/primary",
        }

    def stop_payload(
        self, *, message: str = "Waiting for pnpm install to finish.", tasks=None
    ) -> dict[str, object]:
        return {
            **self.identity(),
            "hook_event_name": "SubagentStop",
            "stop_hook_active": False,
            "agent_transcript_path": str(self.child_transcript),
            "last_assistant_message": message,
            "background_tasks": (
                [
                    {
                        "id": BACKGROUND_ID,
                        "type": "local_bash",
                        "status": "running",
                        "description": "Install web dependencies",
                    }
                ]
                if tasks is None
                else tasks
            ),
        }

    def start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = hook_invoke(monkeypatch, [*self.base, "child-start"], self.identity())
        assert result.exit_code == 0, result.output

    def stop(self, monkeypatch: pytest.MonkeyPatch, payload: dict) -> None:
        result = hook_invoke(monkeypatch, [*self.base, "child-stop"], payload)
        assert result.exit_code == 0, result.output
        assert result.stdout == ""

    def lead_stop(self, monkeypatch: pytest.MonkeyPatch) -> dict | None:
        result = hook_invoke(
            monkeypatch,
            [*self.base, "intake-poll"],
            {
                "session_id": SESSION,
                "hook_event_name": "Stop",
                "transcript_path": str(self.transcript),
            },
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout) if result.stdout.strip() else None

    def events(self, event_type: str) -> list[dict]:
        database = Database.open(self.state_dir / "state.db")
        try:
            rows = database.execute(
                "SELECT aggregate_id, payload_json FROM events "
                "WHERE event_type = ? ORDER BY sequence",
                (event_type,),
            ).fetchall()
        finally:
            database.close()
        return [
            {"aggregate_id": row["aggregate_id"], **json.loads(row["payload_json"])}
            for row in rows
        ]


def test_the_1626_background_install_child_is_named_at_the_next_lead_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance: the child started ``pnpm install`` in the background,
    ended its turn waiting and never reported. ONE lead Stop tells the
    lead which child, which worktree, what is uncommitted, and the
    resume command."""

    scene = Scene(tmp_path)
    scene.child_transcript_background_wait()
    scene.start(monkeypatch)
    scene.stop(monkeypatch, scene.stop_payload())

    [mark] = scene.events(MARK_EVENT)
    assert mark["aggregate_id"] == f"{SESSION}:{CHILD}:1"
    assert mark["reasons"] == [
        f"background_command_running: Install web dependencies ({BACKGROUND_ID})",
        "uncommitted_work: 2 path(s)",
    ]

    decision = scene.lead_stop(monkeypatch)

    assert decision is not None and decision["decision"] == "block"
    [line] = [
        line
        for line in decision["reason"].splitlines()
        if "returned_without_report" in line
    ]
    assert '"606 web install and test"' in line
    assert CHILD in line
    assert str(scene.worktree) in line
    assert "branch infra-606" in line
    assert "2 uncommitted" in line
    assert "package.json" in line and "pnpm-lock.yaml" in line
    assert "background_command_running: Install web dependencies" in line
    assert f'resume with SendMessage(to="{CHILD}")' in line
    # Surfaced exactly once: the next Stop is silent about it.
    assert len(scene.events(SURFACED_EVENT)) == 1
    again = scene.lead_stop(monkeypatch)
    assert again is None or "returned_without_report" not in again.get("reason", "")
    assert len(scene.events(SURFACED_EVENT)) == 1


def test_a_replayed_child_stop_is_a_no_op(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scene = Scene(tmp_path)
    scene.child_transcript_background_wait()
    scene.start(monkeypatch)
    scene.stop(monkeypatch, scene.stop_payload())
    scene.stop(monkeypatch, scene.stop_payload())

    assert len(scene.events(MARK_EVENT)) == 1
    scene.lead_stop(monkeypatch)
    scene.stop(monkeypatch, scene.stop_payload())
    assert len(scene.events(MARK_EVENT)) == 1
    assert len(scene.events(SURFACED_EVENT)) == 1


def _reported_child(scene: Scene, *, worktree: Path) -> None:
    """A child that ran ``cd <worktree> && git status`` and ended with a
    real report: no background command, a non-empty final message."""

    tool_use = "toolu_01GitStatus"
    scene.child_transcript.write_text(
        _lines(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": tool_use,
                            "name": "Bash",
                            "input": {"command": f"cd {worktree} && git status"},
                        }
                    ],
                },
            },
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Done: tests pass."}],
                },
            },
        )
    )


def _push_ready(worktree: Path, tmp_path: Path, name: str) -> None:
    """Commit everything and push to a real bare upstream: clean and
    level with its upstream."""

    remote = tmp_path / f"{name}.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", str(remote)], check=True, capture_output=True
    )
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-q", "-m", "child work")
    _git(worktree, "remote", "add", "origin", str(remote))
    _git(worktree, "push", "-q", "-u", "origin", "infra-606")


def _stop_reasons(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, *, lead_cwd: str | None = None
) -> list[str] | None:
    scene.start(monkeypatch)
    payload = scene.stop_payload(message="Done: tests pass.", tasks=[])
    if lead_cwd is not None:
        payload["cwd"] = lead_cwd
    scene.stop(monkeypatch, payload)
    marks = scene.events(MARK_EVENT)
    return marks[0]["reasons"] if marks else None


def test_a_reported_stop_with_uncommitted_work_in_its_own_worktree_is_marked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scene = Scene(tmp_path)
    _reported_child(scene, worktree=scene.worktree)

    assert _stop_reasons(scene, monkeypatch) == ["uncommitted_work: 2 path(s)"]
    decision = scene.lead_stop(monkeypatch)
    assert decision is not None and "2 uncommitted" in decision["reason"]


def test_a_reported_stop_ahead_of_its_upstream_is_marked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scene = Scene(tmp_path)
    _push_ready(scene.worktree, tmp_path, "upstream")
    (scene.worktree / "later.txt").write_text("later\n")
    _git(scene.worktree, "add", "later.txt")
    _git(scene.worktree, "commit", "-q", "-m", "unpushed")
    _reported_child(scene, worktree=scene.worktree)

    assert _stop_reasons(scene, monkeypatch) == ["unpushed_commits: 1"]


def test_a_reported_clean_pushed_worktree_is_not_marked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scene = Scene(tmp_path)
    _push_ready(scene.worktree, tmp_path, "upstream")
    _reported_child(scene, worktree=scene.worktree)

    assert _stop_reasons(scene, monkeypatch) is None
    decision = scene.lead_stop(monkeypatch)
    assert decision is None or "returned_without_report" not in decision.get(
        "reason", ""
    )


def test_another_worktrees_dirt_does_not_trigger_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child's own worktree is clean and pushed; a different
    worktree (the lead's) is dirty. Only the child's own counts."""

    scene = Scene(tmp_path)  # scene.worktree is the dirty one
    other = tmp_path / "wt-child"
    other.mkdir()
    _git(other, "init", "-q", "-b", "infra-606")
    _git(other, "config", "user.email", "t@example.invalid")
    _git(other, "config", "user.name", "t")
    (other / "a.txt").write_text("a\n")
    _push_ready(other, tmp_path, "child-upstream")
    _reported_child(scene, worktree=other)

    assert _stop_reasons(scene, monkeypatch, lead_cwd=str(scene.worktree)) is None


def test_a_child_working_in_the_leads_own_worktree_is_not_judged_on_its_dirt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scene = Scene(tmp_path)
    _reported_child(scene, worktree=scene.worktree)

    assert _stop_reasons(scene, monkeypatch, lead_cwd=str(scene.worktree)) is None


def test_an_empty_final_message_is_marked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scene = Scene(tmp_path)
    scene.child_transcript.write_text("")
    scene.start(monkeypatch)
    scene.stop(monkeypatch, scene.stop_payload(message="   ", tasks=[]))

    [mark] = scene.events(MARK_EVENT)
    assert mark["reasons"] == ["empty_final_message"]


def test_a_stop_without_any_final_message_evidence_is_not_marked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A payload with no ``last_assistant_message`` and no readable
    child transcript is absence of evidence, not an empty message."""

    scene = Scene(tmp_path)
    scene.start(monkeypatch)
    scene.stop(monkeypatch, {**scene.identity(), "hook_event_name": "SubagentStop"})

    assert scene.events(MARK_EVENT) == []


def test_a_replayed_stop_after_a_reported_completion_is_never_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The execution settled on a real report; a late replay of a stop
    (here carrying a running command and a waiting message) finds no
    open execution and judges nothing."""

    scene = Scene(tmp_path)
    _git(scene.worktree, "add", "-A")
    _git(scene.worktree, "commit", "-q", "-m", "child work")
    scene.child_transcript_background_wait(notified=True)
    scene.start(monkeypatch)
    scene.stop(
        monkeypatch,
        scene.stop_payload(message="Done: tests pass.", tasks=[]),
    )
    scene.stop(monkeypatch, scene.stop_payload())

    assert scene.events(MARK_EVENT) == []


def _reserve_packet_for_the_execution(scene: Scene, *, deferred: bool) -> None:
    tool_use_id = "toolu_01AgentLaunch"
    now = "2026-09-29T16:26:00+00:00"
    database = Database.open(scene.state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_children SET tool_use_id = ? "
                "WHERE session_id = ? AND child_id = ?",
                (tool_use_id, SESSION, CHILD),
            )
            connection.execute(
                "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
                "cell_id, session_id, generation, model_tier, effort, "
                "allowed_files_json, worktree, depends_on_json, red_test, "
                "verification_json, invariants, resource_note, state, "
                "tool_use_id, created_at, updated_at) VALUES ('pkt-1', "
                "'INFRA-606', 'demo', 'cell-1', ?, 1, 'sonnet', 'medium', '[]', "
                "?, '[]', '', '[]', '', '', 'reserved', ?, ?, ?)",
                (SESSION, str(scene.worktree), tool_use_id, now, now),
            )
            if deferred:
                EventStore(database).append(
                    connection,
                    EventInput(
                        event_type="lead_child.packet_settlement_deferred",
                        aggregate_type="lead_child",
                        aggregate_id=f"{SESSION}:{tool_use_id}",
                        payload={"reason": "worktree unreadable"},
                    ),
                )
    finally:
        database.close()


@pytest.mark.parametrize("deferred", [False, True])
def test_a_deferred_packet_settlement_is_not_a_missing_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deferred: bool
) -> None:
    """A packet the tracker deliberately left reserved (settlement
    deferred for the recovery sweep) is not ``packet_still_reserved``."""

    scene = Scene(tmp_path)
    _git(scene.worktree, "add", "-A")
    _git(scene.worktree, "commit", "-q", "-m", "child work")
    scene.child_transcript_background_wait(notified=True)
    scene.start(monkeypatch)
    scene.stop(monkeypatch, scene.stop_payload(message="Done.", tasks=[]))
    _reserve_packet_for_the_execution(scene, deferred=deferred)

    database = Database.open(scene.state_dir / "state.db")
    try:
        gap = mark_returned_without_report(
            database,
            session_id=SESSION,
            child_id=CHILD,
            execution=1,
            payload=scene.stop_payload(message="Done.", tasks=[]),
            transcript_path=str(scene.transcript),
            agent_transcript_path=str(scene.child_transcript),
        )
    finally:
        database.close()

    if deferred:
        assert gap is None and scene.events(MARK_EVENT) == []
    else:
        [mark] = scene.events(MARK_EVENT)
        assert mark["reasons"] == ["packet_still_reserved: pkt-1"]


def test_a_child_resumed_before_the_lead_stop_is_not_surfaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lead already resumed it (a new execution started): the stale
    mark is retired silently, never shown."""

    scene = Scene(tmp_path)
    scene.child_transcript_background_wait()
    scene.start(monkeypatch)
    scene.stop(monkeypatch, scene.stop_payload())
    scene.start(monkeypatch)  # the resume's SubagentStart: execution 2

    decision = scene.lead_stop(monkeypatch)

    assert decision is None or "returned_without_report" not in decision.get(
        "reason", ""
    )
    [surfaced] = scene.events(SURFACED_EVENT)
    assert surfaced["suppressed"] == "resumed"


def test_the_stop_callback_prints_the_same_one_line(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The managed Stop entry point (``stop-callback``) prints the same
    block decision ``intake-poll`` computes, as one JSON object."""

    from hermes_orchestrator import cli as cli_module
    from tests.test_cli import _FakeHookStdin, base_arguments, invoke

    tmp_path, _ = configured_repo
    scene = Scene(tmp_path)
    scene.child_transcript_background_wait()
    scene.start(monkeypatch)
    scene.stop(monkeypatch, scene.stop_payload())

    monkeypatch.delenv("CMUX_CLAUDE_HOOKS_DISABLED", raising=False)
    payload = json.dumps(
        {
            "session_id": SESSION,
            "hook_event_name": "Stop",
            "transcript_path": str(scene.transcript),
        }
    ).encode("utf-8")
    monkeypatch.setattr(cli_module.sys, "stdin", _FakeHookStdin(payload))
    result = invoke([*base_arguments(configured_repo), "stop-callback"])

    assert result.exit_code == 0, result.output
    decision = json.loads(result.stdout)
    assert decision["decision"] == "block"
    assert f'resume with SendMessage(to="{CHILD}")' in decision["reason"]
