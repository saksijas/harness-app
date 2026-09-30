"""INFRA-612: ``child-stop`` reads a lead transcript in bounded memory.

The SubagentStop hook used to load the lead's whole transcript -- several
times over -- to bind launch results, read task notifications and settle
reserved packets. A real lead transcript reaches 30-120 MB, and one hook
call cost 4-5 GB RSS.

These tests drive the REAL ``child-stop`` entry point (``cli.main`` with
the hook payload on stdin, exactly as Claude Code runs it) against a
schema-shaped synthetic lead transcript: the record shapes are the ones
captured from Claude Code 2.1.273 in
``tests/fixtures/native_subagent_hooks/`` (assistant ``tool_use``
records, launch-result ``user`` records carrying ``toolUseResult``,
queued and delivered ``<task-notification>`` records, the
``<session>/subagents/agent-<id>.{jsonl,meta.json}`` layout), each with
its own session, agent and tool-use ids, uuids and timestamps.

One scenario covers every transcript read the hook makes: child A stops
(its launch result binds its ``tool_use_id`` and settles its reserved
packet), child B is still running (nothing changes), and child C already
has a ``completed`` notification in the lead transcript (the stale-child
reconciliation settles it). The durable outcome on a small transcript is
pinned; the same records buried in a large transcript of realistic
filler must give exactly the same outcome, without the transcript ever
being read whole and with a peak Python allocation far below its size.
"""

from __future__ import annotations

import builtins
import io
import json
import tracemalloc
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.subagent_packets import SubagentPackets
from tests.test_cli import _seed_idle_runnable_seat_for_hooks, hook_invoke

SESSION = "5e551011-6120-4612-8612-000000000612"
AGENTS = {
    "a": "a1111111111111111",
    "b": "b2222222222222222",
    "c": "c3333333333333333",
}
TOOL_USES = {
    "a": "toolu_01AAAAAAAAAAAAAAAAAAAAAAAA",
    "b": "toolu_01BBBBBBBBBBBBBBBBBBBBBBBB",
    "c": "toolu_01CCCCCCCCCCCCCCCCCCCCCCCC",
}
START = datetime(2026, 9, 29, 9, tzinfo=UTC)

#: The large transcript's target size. Big enough that reading it whole
#: dwarfs the bound below, small enough to generate and scan quickly.
LARGE_BYTES = 24 * 1024 * 1024
#: Peak traced Python allocation allowed for one child-stop against the
#: large transcript. Reading it whole costs at least its size again as
#: text (plus a list of every line); streaming holds one line at a time.
PEAK_BOUND_BYTES = 6 * 1024 * 1024


class _Clock:
    """Distinct, increasing ``timestamp`` and ``uuid`` fields, chained
    through ``parentUuid`` like a real session."""

    def __init__(self) -> None:
        self.at = START
        self.parent: str | None = None

    def envelope(self, record_type: str) -> dict[str, Any]:
        self.at += timedelta(milliseconds=731)
        record_uuid = str(uuid.uuid4())
        envelope: dict[str, Any] = {
            "parentUuid": self.parent,
            "isSidechain": False,
            "type": record_type,
            "uuid": record_uuid,
            "timestamp": self.at.isoformat().replace("+00:00", "Z"),
            "userType": "external",
            "entrypoint": "sdk-cli",
            "cwd": "/HOME/proj",
            "sessionId": SESSION,
            "version": "2.1.273",
            "gitBranch": "main",
        }
        self.parent = record_uuid
        return envelope


def _assistant_tool_use(
    clock: _Clock, tool_use_id: str, name: str, tool_input: dict[str, Any]
) -> str:
    record = clock.envelope("assistant")
    record["message"] = {
        "model": "claude-opus-5-5",
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": tool_use_id,
                "name": name,
                "input": tool_input,
                "caller": {"type": "direct"},
            }
        ],
        "stop_reason": "tool_use",
        "usage": {
            "input_tokens": 10,
            "cache_creation_input_tokens": 1679,
            "cache_read_input_tokens": 23618,
            "output_tokens": 160,
        },
    }
    record["requestId"] = f"req_{uuid.uuid4().hex[:24]}"
    return json.dumps(record)


def _launch_result(clock: _Clock, key: str) -> str:
    """The captured launch-result shape: a ``tool_result`` naming the
    Agent call's ``tool_use_id`` and a top-level ``toolUseResult``
    carrying the child's ``agentId``."""

    agent = AGENTS[key]
    text = (
        "Async agent launched successfully.\n"
        f"agentId: {agent} (use SendMessage with to: '{agent}' to continue "
        "this agent)"
    )
    record = clock.envelope("user")
    record["promptId"] = str(uuid.uuid4())
    record["message"] = {
        "role": "user",
        "content": [
            {
                "tool_use_id": TOOL_USES[key],
                "type": "tool_result",
                "content": [{"type": "text", "text": text}],
            }
        ],
    }
    record["toolUseResult"] = {
        "isAsync": True,
        "status": "async_launched",
        "agentId": agent,
        "description": f"packet child {key}",
        "prompt": f"work on packet {key}",
    }
    return json.dumps(record)


def _notification_body(key: str, status: str) -> str:
    agent = AGENTS[key]
    return (
        "<task-notification>\n"
        f"<task-id>{agent}</task-id>\n"
        f"<tool-use-id>{TOOL_USES[key]}</tool-use-id>\n"
        f"<output-file>/HOME/{SESSION}/tasks/{agent}.output</output-file>\n"
        f"<status>{status}</status>\n"
        f'<summary>Agent "packet child {key}" finished</summary>\n'
        "<result>done</result>\n"
        "</task-notification>"
    )


def _notification_records(clock: _Clock, key: str, status: str) -> list[str]:
    """Both captured notification shapes: the queue-operation enqueue
    and the ``user`` record that delivers it to the lead."""

    body = _notification_body(key, status)
    clock.at += timedelta(milliseconds=97)
    queued = {
        "type": "queue-operation",
        "operation": "enqueue",
        "timestamp": clock.at.isoformat().replace("+00:00", "Z"),
        "sessionId": SESSION,
        "content": body,
    }
    delivered = clock.envelope("user")
    delivered["promptId"] = str(uuid.uuid4())
    delivered["message"] = {"role": "user", "content": body}
    delivered["origin"] = {"kind": "task-notification"}
    return [json.dumps(queued), json.dumps(delivered)]


_FILLER_TEXT = (
    "Reading the module to find where the transcript is scanned; the "
    "hook binds launch results, reads notifications and settles packets. "
) * 24


def _filler_turn(clock: _Clock, turn: int) -> list[str]:
    """One realistic lead turn: an assistant text + Bash ``tool_use``,
    then its ``tool_result`` with a ``toolUseResult`` (so the launch
    needle matches it too, as it does for most real tool results), and
    a SendMessage result naming an unrelated agent (the ``agentId``
    needle matches that one)."""

    tool_use_id = f"toolu_01F{turn:023d}"
    assistant = clock.envelope("assistant")
    assistant["message"] = {
        "model": "claude-opus-5-5",
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "content": [
            {"type": "text", "text": _FILLER_TEXT},
            {
                "type": "tool_use",
                "id": tool_use_id,
                "name": "Bash",
                "input": {"command": f"grep -n transcript src/{turn}.py"},
            },
        ],
        "usage": {"input_tokens": 10, "output_tokens": 400},
    }
    result = clock.envelope("user")
    output = f"src/{turn}.py:{turn}: transcript = read(path)\n" * 20
    result["message"] = {
        "role": "user",
        "content": [
            {
                "tool_use_id": tool_use_id,
                "type": "tool_result",
                "content": output,
                "is_error": False,
            }
        ],
    }
    result["toolUseResult"] = {
        "stdout": output,
        "stderr": "",
        "interrupted": False,
    }
    lines = [json.dumps(assistant), json.dumps(result)]
    if turn % 50 == 0:
        other = f"f{turn:016d}"
        resumed = clock.envelope("user")
        resumed["message"] = {
            "role": "user",
            "content": [
                {
                    "tool_use_id": f"toolu_01S{turn:023d}",
                    "type": "tool_result",
                    "content": [{"type": "text", "text": f"resumed {other}"}],
                }
            ],
        }
        resumed["toolUseResult"] = {
            "success": True,
            "resumedAgentId": other,
            "agentId": other,
        }
        lines.append(json.dumps(resumed))
    return lines


def _events(clock: _Clock) -> list[list[str]]:
    """The scenario's meaningful records, in session order, as groups
    so filler can be interleaved between them."""

    groups: list[list[str]] = []
    for key in ("a", "b", "c"):
        groups.append(
            [
                _assistant_tool_use(
                    clock,
                    TOOL_USES[key],
                    "Agent",
                    {
                        "description": f"packet child {key}",
                        "prompt": f"work on packet {key}",
                        "subagent_type": "general-purpose",
                        "run_in_background": True,
                    },
                ),
                _launch_result(clock, key),
            ]
        )
    groups.append(_notification_records(clock, "c", "completed"))
    return groups


def write_lead_transcript(directory: Path, *, filler_bytes: int) -> Path:
    """The lead transcript plus its ``subagents`` folder. With
    ``filler_bytes`` > 0 the scenario records are spread through that
    much realistic filler (and more filler follows the last one)."""

    directory.mkdir(parents=True, exist_ok=True)
    transcript = directory / f"{SESSION}.jsonl"
    clock = _Clock()
    groups = _events(clock)
    slice_bytes = filler_bytes // (len(groups) + 1)
    turn = 0
    with transcript.open("w", encoding="utf-8") as handle:

        def filler(budget: int) -> None:
            nonlocal turn
            written = 0
            while written < budget:
                turn += 1
                for line in _filler_turn(clock, turn):
                    handle.write(line + "\n")
                    written += len(line) + 1

        for group in groups:
            filler(slice_bytes)
            for line in group:
                handle.write(line + "\n")
        filler(slice_bytes)

    subagents = directory / SESSION / "subagents"
    subagents.mkdir(parents=True, exist_ok=True)
    for key, agent in AGENTS.items():
        meta = {
            "agentType": "general-purpose",
            "description": f"packet child {key}",
            "toolUseId": TOOL_USES[key],
            "spawnDepth": 1,
        }
        (subagents / f"agent-{agent}.meta.json").write_text(
            json.dumps(meta), encoding="utf-8"
        )
        child = _Clock()
        child_record = child.envelope("user")
        child_record["isSidechain"] = True
        child_record["agentId"] = agent
        child_record["message"] = {"role": "user", "content": f"work {key}"}
        (subagents / f"agent-{agent}.jsonl").write_text(
            json.dumps(child_record) + "\n", encoding="utf-8"
        )
    return transcript


@dataclass(frozen=True)
class Outcome:
    children: tuple[tuple[str, str, str | None], ...]
    packets: tuple[tuple[str, str], ...]
    event_types: tuple[str, ...]


def _seed_packets(state_dir: Path) -> dict[str, str]:
    database = Database.open(state_dir / "state.db")
    try:
        packets = SubagentPackets(database, events=EventStore(database))
        by_key: dict[str, str] = {}
        for key in ("a", "b", "c"):
            packet = packets.create(
                issue_id="INFRA-1",
                project_key="demo",
                cell_id="cell-idle",
                session_id=SESSION,
                generation=1,
                model_tier="sonnet",
                effort="medium",
                allowed_files=(f"{key}.py",),
                worktree=f"/w/{key}",
                depends_on=(),
                red_test="uv run pytest -q",
                verification=("uv run pytest -q",),
                invariants="none",
                resource_note="one child",
            )
            packets.reserve(
                packet.packet_id, session_id=SESSION, tool_use_id=TOOL_USES[key]
            )
            by_key[packet.packet_id] = key
        return by_key
    finally:
        database.close()


def _outcome(state_dir: Path, packet_keys: dict[str, str]) -> Outcome:
    agent_keys = {agent: key for key, agent in AGENTS.items()}
    database = Database.open(state_dir / "state.db")
    try:
        children = tuple(
            sorted(
                (
                    agent_keys[str(row["child_id"])],
                    str(row["state"]),
                    None if row["tool_use_id"] is None else str(row["tool_use_id"]),
                )
                for row in database.execute(
                    "SELECT child_id, state, tool_use_id FROM lead_children "
                    "WHERE session_id = ?",
                    (SESSION,),
                ).fetchall()
            )
        )
        packets = tuple(
            sorted(
                (packet_keys[str(row["packet_id"])], str(row["state"]))
                for row in database.execute(
                    "SELECT packet_id, state FROM subagent_packets"
                ).fetchall()
            )
        )
        event_types = tuple(
            sorted(
                str(row["event_type"])
                for row in database.execute(
                    "SELECT event_type FROM events WHERE event_type LIKE "
                    "'lead_child%' OR event_type LIKE 'subagent_packet%'"
                ).fetchall()
            )
        )
    finally:
        database.close()
    return Outcome(children=children, packets=packets, event_types=event_types)


def _start_children(
    monkeypatch: pytest.MonkeyPatch, base: list[str], transcript: Path
) -> None:
    for agent in AGENTS.values():
        payload = {
            "session_id": SESSION,
            "agent_id": agent,
            "transcript_path": str(transcript),
            "hook_event_name": "SubagentStart",
        }
        assert hook_invoke(monkeypatch, [*base, "child-start"], payload).exit_code == 0


def _stop_payload(transcript: Path) -> dict[str, object]:
    return {
        "session_id": SESSION,
        "agent_id": AGENTS["a"],
        "transcript_path": str(transcript),
        "hook_event_name": "SubagentStop",
        "stop_hook_active": False,
    }


def _prepare(root: Path, filler_bytes: int) -> tuple[list[str], Path, dict[str, str]]:
    repo_root = root / "repo"
    repo_root.mkdir(parents=True)
    config = repo_root / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {repo_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    state_dir = repo_root / "state"
    state_dir.mkdir()
    _seed_idle_runnable_seat_for_hooks(state_dir, session_id=SESSION)
    packet_keys = _seed_packets(state_dir)
    transcript = write_lead_transcript(
        root / "projects" / "-HOME-proj", filler_bytes=filler_bytes
    )
    base = ["--repo-root", str(repo_root), "--state-dir", str(state_dir)]
    return base, transcript, packet_keys


#: The durable outcome of A's stop, pinned from the small transcript:
#: every child is bound to its own launch ``tool_use_id``; A completes
#: and its packet returns; B keeps running and holding its packet; C's
#: ``completed`` notification settles it (and its packet) on A's stop.
#: The same outcome was checked against the pre-INFRA-612 code.
EXPECTED_CHILDREN = (
    ("a", "completed", TOOL_USES["a"]),
    ("b", "started", TOOL_USES["b"]),
    ("c", "completed", TOOL_USES["c"]),
)
EXPECTED_PACKETS = (("a", "returned"), ("b", "reserved"), ("c", "returned"))


def test_child_stop_outcome_on_a_small_schema_shaped_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, transcript, packet_keys = _prepare(tmp_path, filler_bytes=0)
    _start_children(monkeypatch, base, transcript)

    assert (
        hook_invoke(
            monkeypatch, [*base, "child-stop"], _stop_payload(transcript)
        ).exit_code
        == 0
    )

    outcome = _outcome(Path(base[-1]), packet_keys)
    assert outcome.children == EXPECTED_CHILDREN
    assert outcome.packets == EXPECTED_PACKETS


class _WholeReadRefused(AssertionError):
    """Raised on a whole read of the guarded transcript -- and recorded,
    since the hook fails open and would swallow it."""

    seen: ClassVar[list[str]] = []

    def __init__(self, message: str) -> None:
        super().__init__(message)
        _WholeReadRefused.seen.append(message)


def _guard_whole_reads(monkeypatch: pytest.MonkeyPatch, guarded: Path) -> list[str]:
    """Refuse every whole-file read of ``guarded`` (``Path.read_text``/
    ``read_bytes``, and ``read()``/``readlines()`` with no size on any
    handle opened on it). Line iteration and bounded reads stay
    allowed. Returns the list of opens seen on it."""

    target = str(guarded.resolve())
    opened: list[str] = []
    real_open = builtins.open

    def _is_target(file: object) -> bool:
        try:
            return str(Path(file).resolve()) == target  # type: ignore[arg-type]
        except TypeError:
            return False

    class _Handle:
        def __init__(self, handle: Any) -> None:
            self._handle = handle

        def read(self, size: int = -1) -> Any:
            if size is None or size < 0:
                raise _WholeReadRefused(f"read() of the whole of {target}")
            return self._handle.read(size)

        def readlines(self, hint: int = -1) -> Any:
            raise _WholeReadRefused(f"readlines() of {target}")

        def __iter__(self) -> Iterator[Any]:
            return iter(self._handle)

        def __next__(self) -> Any:
            return next(self._handle)

        def __enter__(self) -> _Handle:
            return self

        def __exit__(self, *exc: object) -> None:
            self._handle.close()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._handle, name)

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        handle = real_open(file, *args, **kwargs)
        if _is_target(file):
            opened.append(str(args[0] if args else kwargs.get("mode", "r")))
            return _Handle(handle)
        return handle

    def refuse_path_read(self: Path, *args: Any, **kwargs: Any) -> Any:
        if _is_target(self):
            raise _WholeReadRefused(f"Path read of the whole of {target}")
        return real_read_text(self, *args, **kwargs)

    def refuse_path_bytes(self: Path) -> bytes:
        if _is_target(self):
            raise _WholeReadRefused(f"Path.read_bytes of {target}")
        return real_read_bytes(self)

    real_read_text = Path.read_text
    real_read_bytes = Path.read_bytes
    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    monkeypatch.setattr(Path, "read_text", refuse_path_read)
    monkeypatch.setattr(Path, "read_bytes", refuse_path_bytes)
    return opened


def test_child_stop_streams_a_large_lead_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both seeded before the first hook call: ``hook_invoke`` undoes
    # every monkeypatch, conftest's worktree-identity seam included.
    small_base, small_transcript, small_keys = _prepare(
        tmp_path / "small", filler_bytes=0
    )
    base, transcript, packet_keys = _prepare(
        tmp_path / "large", filler_bytes=LARGE_BYTES
    )
    _start_children(monkeypatch, small_base, small_transcript)
    assert (
        hook_invoke(
            monkeypatch, [*small_base, "child-stop"], _stop_payload(small_transcript)
        ).exit_code
        == 0
    )
    small = _outcome(Path(small_base[-1]), small_keys)

    size = transcript.stat().st_size
    assert size >= LARGE_BYTES
    _start_children(monkeypatch, base, transcript)

    # ``hook_invoke`` undoes every monkeypatch when it returns, so the
    # guard is installed inside the stdin patch it makes.
    from hermes_orchestrator import cli as cli_module

    payload = json.dumps(_stop_payload(transcript))
    monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO(payload))
    _WholeReadRefused.seen.clear()
    opened = _guard_whole_reads(monkeypatch, transcript)
    from tests.test_cli import invoke

    tracemalloc.start()
    try:
        result = invoke([*base, "child-stop"])
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        monkeypatch.undo()

    assert result.exit_code == 0
    # The hook fails open and would swallow a refused whole read, so
    # the refusals are recorded; the opens prove the transcript really
    # was consulted.
    assert _WholeReadRefused.seen == []
    assert opened, "child-stop never opened the lead transcript"
    assert all("b" in mode for mode in opened), opened
    assert peak < PEAK_BOUND_BYTES, (
        f"child-stop peaked at {peak:,} traced bytes on a {size:,}-byte transcript"
    )
    large = _outcome(Path(base[-1]), packet_keys)
    assert large == small
    assert large.children == EXPECTED_CHILDREN
